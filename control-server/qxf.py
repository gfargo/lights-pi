"""QLC+ fixture definitions (.qxf): read, write and validate.

``fixture_definitions.py`` reads definitions for channel labels and roles and
drops what it doesn't need. This module keeps everything, so a profile can be
edited and written back without losing anything. Pure: no files, no app.

A profile is plain JSON-able data (the same shape the editor API uses)::

    {"creator": {"name", "version", "author"} | None,
     "manufacturer": str, "model": str, "type": str,
     "channels": [{"name", "default": int|None, "preset": str|None,
                   "group": str|None, "byte": 0|1, "colour": str|None,
                   "capabilities": [{"min", "max", "name", "preset",
                                     "res1", "res2", "res", "color", "color2",
                                     "aliases": [{"mode", "channel", "with"}]}]}],
     "modes": [{"name", "physical": dict|None,
                "channels": [{"name", "acts_on": int|None}],   # DMX order
                "heads": [[offset, ...]]}],
     "physical": {"Bulb": {...}, "Dimensions": {...}, ...} | None}

Physical data keeps the XML's own names and its values as strings, so "1.2"
doesn't come back as "1.2000000000000002".

The rules come from QLC+'s fixture.xsd and its loader. Where QLC+ would
silently drop or change something (an overlapping range, an unknown group, a
mode channel that doesn't exist) it is an error here.
"""
import re
import xml.etree.ElementTree as ET
from xml.parsers import expat

NAMESPACE = "http://www.qlcplus.org/FixtureDefinition"

TYPES = (
    "Color Changer", "Dimmer", "Effect", "Fan", "Flower", "Hazer", "Laser", "Moving Head", "Other",
    "Scanner", "Smoke", "Strobe", "LED Bar (Beams)", "LED Bar (Pixels)",
)
GROUPS = (
    "Intensity", "Colour", "Gobo", "Prism", "Shutter", "Beam", "Speed", "Effect", "Pan", "Tilt",
    "Maintenance", "Nothing",
)
COLOURS = (
    "Generic", "Red", "Green", "Blue", "Cyan", "Magenta", "Yellow", "Amber", "White", "UV", "Lime", "Indigo",
)
CHANNEL_PRESETS = tuple(
    [f"Intensity{name}{fine}"
     for name in ("MasterDimmer", "Dimmer", "Red", "Green", "Blue", "Cyan", "Magenta", "Yellow", "Amber",
                  "White", "UV", "Indigo", "Lime", "Hue", "Saturation", "Lightness", "Value")
     for fine in ("", "Fine")]
    + """PositionPan PositionPanFine PositionTilt PositionTiltFine PositionXAxis PositionYAxis
    SpeedPanSlowFast SpeedPanFastSlow SpeedTiltSlowFast SpeedTiltFastSlow SpeedPanTiltSlowFast
    SpeedPanTiltFastSlow ColorMacro ColorWheel ColorWheelFine ColorRGBMixer ColorCTOMixer ColorCTCMixer
    ColorCTBMixer GoboWheel GoboWheelFine GoboIndex GoboIndexFine ShutterStrobeSlowFast
    ShutterStrobeFastSlow ShutterIrisMinToMax ShutterIrisMaxToMin ShutterIrisFine BeamFocusNearFar
    BeamFocusFarNear BeamFocusFine BeamZoomSmallBig BeamZoomBigSmall BeamZoomFine PrismRotationSlowFast
    PrismRotationFastSlow NoFunction""".split()
)
CAPABILITY_PRESETS = tuple(
    """SlowToFast FastToSlow NearToFar FarToNear BigToSmall SmallToBig ShutterOpen ShutterClose
    StrobeSlowToFast StrobeFastToSlow StrobeRandom StrobeRandomSlowToFast StrobeRandomFastToSlow
    PulseSlowToFast PulseFastToSlow RampUpSlowToFast RampUpFastToSlow RampDownSlowToFast
    RampDownFastToSlow StrobeFrequency StrobeFreqRange PulseFrequency PulseFreqRange RampUpFrequency
    RampUpFreqRange RampDownFrequency RampDownFreqRange RotationStop RotationIndexed RotationClockwise
    RotationClockwiseSlowToFast RotationClockwiseFastToSlow RotationCounterClockwise
    RotationCounterClockwiseSlowToFast RotationCounterClockwiseFastToSlow ColorMacro ColorDoubleMacro
    ColorWheelIndex GoboMacro GoboShakeMacro GenericPicture PrismEffectOn PrismEffectOff LampOn LampOff
    ResetAll ResetPanTilt ResetPan ResetTilt ResetMotors ResetGobo ResetColor ResetCMY ResetCTO
    ResetEffects ResetPrism ResetBlades ResetIris ResetFrost ResetZoom SilentModeOn SilentModeOff
    SilentModeAutomatic Alias""".split()
)
# What a capability preset keeps in Res1 and Res2 (QLCCapability::presetType
# and presetUnits in QLC+ 4.14): one or two colours, a picture in QLC+'s gobo
# folder, or one or two numbers. Other presets keep nothing.
RESOURCES = {
    **{preset: {"kind": "value", "units": "Hz"}
       for preset in ("StrobeFrequency", "PulseFrequency", "RampUpFrequency", "RampDownFrequency")},
    "PrismEffectOn": {"kind": "value", "units": "Faces"},
    **{preset: {"kind": "range", "units": "Hz"}
       for preset in ("StrobeFreqRange", "PulseFreqRange", "RampUpFreqRange", "RampDownFreqRange")},
    "ColorMacro": {"kind": "color", "units": None},
    "ColorDoubleMacro": {"kind": "colors", "units": None},
    **{preset: {"kind": "picture", "units": None} for preset in ("GoboMacro", "GoboShakeMacro", "GenericPicture")},
}
CONNECTORS = (
    "3-pin", "5-pin", "3-pin and 5-pin", "3-pin IP65", "5-pin IP65", "3.5 mm stereo jack", "Wireless", "Other",
)

# Physical data: element -> (required attributes, optional attributes), in the
# order QLC+ writes both.
PHYSICAL = {
    "Bulb": (("Type", "Lumens", "ColourTemperature"), ()),
    "Dimensions": (("Weight", "Width", "Height", "Depth"), ()),
    "Lens": (("Name", "DegreesMin", "DegreesMax"), ("PrismFaces",)),
    "Focus": (("Type", "PanMax", "TiltMax"), ()),
    "Layout": ((), ("Width", "Height")),
    "Technical": (("PowerConsumption", "DmxConnector"), ()),
}
PHYSICAL_REQUIRED = ("Bulb", "Dimensions", "Lens", "Focus")
_WHOLE = {"Lumens", "ColourTemperature", "Width", "Height", "Depth", "PanMax", "TiltMax", "PrismFaces",
          "PowerConsumption"}
_DECIMAL = {"Weight", "DegreesMin", "DegreesMax"}

DEFAULT_CREATOR = {"name": "lights-pi", "version": "1", "author": ""}

# What XML 1.0 can't hold at all, escaped or not.
_XML_ILLEGAL = re.compile("[^\t\n\r -퟿-�\U00010000-\U0010ffff]")
_ALIAS_INDENT = "\n   "


# The colour names QLC+ reads in Res1/Res2: Qt 5's table (qcolor.cpp rgbTbl,
# SVG's names and "transparent"), by name without spaces, lower case.
_QT_COLOURS = """
    aliceblue f0f8ff antiquewhite faebd7 aqua 00ffff aquamarine 7fffd4 azure f0ffff beige f5f5dc bisque
    ffe4c4 black 000000 blanchedalmond ffebcd blue 0000ff blueviolet 8a2be2 brown a52a2a burlywood
    deb887 cadetblue 5f9ea0 chartreuse 7fff00 chocolate d2691e coral ff7f50 cornflowerblue 6495ed
    cornsilk fff8dc crimson dc143c cyan 00ffff darkblue 00008b darkcyan 008b8b darkgoldenrod b8860b
    darkgray a9a9a9 darkgreen 006400 darkgrey a9a9a9 darkkhaki bdb76b darkmagenta 8b008b darkolivegreen
    556b2f darkorange ff8c00 darkorchid 9932cc darkred 8b0000 darksalmon e9967a darkseagreen 8fbc8f
    darkslateblue 483d8b darkslategray 2f4f4f darkslategrey 2f4f4f darkturquoise 00ced1 darkviolet
    9400d3 deeppink ff1493 deepskyblue 00bfff dimgray 696969 dimgrey 696969 dodgerblue 1e90ff firebrick
    b22222 floralwhite fffaf0 forestgreen 228b22 fuchsia ff00ff gainsboro dcdcdc ghostwhite f8f8ff gold
    ffd700 goldenrod daa520 gray 808080 green 008000 greenyellow adff2f grey 808080 honeydew f0fff0
    hotpink ff69b4 indianred cd5c5c indigo 4b0082 ivory fffff0 khaki f0e68c lavender e6e6fa
    lavenderblush fff0f5 lawngreen 7cfc00 lemonchiffon fffacd lightblue add8e6 lightcoral f08080
    lightcyan e0ffff lightgoldenrodyellow fafad2 lightgray d3d3d3 lightgreen 90ee90 lightgrey d3d3d3
    lightpink ffb6c1 lightsalmon ffa07a lightseagreen 20b2aa lightskyblue 87cefa lightslategray 778899
    lightslategrey 778899 lightsteelblue b0c4de lightyellow ffffe0 lime 00ff00 limegreen 32cd32 linen
    faf0e6 magenta ff00ff maroon 800000 mediumaquamarine 66cdaa mediumblue 0000cd mediumorchid ba55d3
    mediumpurple 9370db mediumseagreen 3cb371 mediumslateblue 7b68ee mediumspringgreen 00fa9a
    mediumturquoise 48d1cc mediumvioletred c71585 midnightblue 191970 mintcream f5fffa mistyrose ffe4e1
    moccasin ffe4b5 navajowhite ffdead navy 000080 oldlace fdf5e6 olive 808000 olivedrab 6b8e23 orange
    ffa500 orangered ff4500 orchid da70d6 palegoldenrod eee8aa palegreen 98fb98 paleturquoise afeeee
    palevioletred db7093 papayawhip ffefd5 peachpuff ffdab9 peru cd853f pink ffc0cb plum dda0dd
    powderblue b0e0e6 purple 800080 red ff0000 rosybrown bc8f8f royalblue 4169e1 saddlebrown 8b4513
    salmon fa8072 sandybrown f4a460 seagreen 2e8b57 seashell fff5ee sienna a0522d silver c0c0c0 skyblue
    87ceeb slateblue 6a5acd slategray 708090 slategrey 708090 snow fffafa springgreen 00ff7f steelblue
    4682b4 tan d2b48c teal 008080 thistle d8bfd8 tomato ff6347 transparent 000000 turquoise 40e0d0
    violet ee82ee wheat f5deb3 white ffffff whitesmoke f5f5f5 yellow ffff00 yellowgreen 9acd32
""".split()
QT_COLOUR_NAMES = {name: f"#{rgb}" for name, rgb in zip(_QT_COLOURS[::2], _QT_COLOURS[1::2], strict=True)}


def is_colour(value) -> bool:
    """A colour as QLC+ writes one: #rrggbb (either case)."""
    return isinstance(value, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", value) is not None


def qt_colour(value) -> str | None:
    """The #rrggbb QLC+ saves for a colour it reads with QColor(value): Qt
    takes #rgb, #rrggbb, #aarrggbb, #rrrgggbbb, #rrrrggggbbbb and its colour
    names. None when QColor rejects it, and QLC+ drops the colour."""
    if not isinstance(value, str) or not value:
        return None
    if value[0] != "#":
        return QT_COLOUR_NAMES.get(re.sub(r"[ \t]", "", value).lower())
    digits = value[1:]
    if not re.fullmatch(r"[0-9a-fA-F]+", digits):
        return None
    size = {3: 1, 6: 2, 8: 2, 9: 3, 12: 4}.get(len(digits))
    if size is None:
        return None
    fields = [int(digits[i:i + size], 16) for i in range(0, len(digits), size)][-3:]   # #aarrggbb: no alpha
    wide = {1: lambda v: v * 0x1111, 2: lambda v: v * 0x101, 3: lambda v: (v << 4) | (v >> 8), 4: lambda v: v}[size]
    return "#" + "".join(f"{(w - (w >> 8) + 0x80) >> 8:02x}" for w in map(wide, fields))   # Qt's qt_div_257


def _is_number(value: str) -> bool:
    """What QString::toFloat reads (it allows a sign and spaces around)."""
    return re.fullmatch(r"\s*[-+]?(\d+(\.\d*)?|\.\d+)([eE][-+]?\d+)?\s*", value) is not None


class ProfileError(ValueError):
    """The input isn't a fixture definition, or isn't shaped like a profile."""


# ---------------------------------------------------------------------------
# Reading XML
# ---------------------------------------------------------------------------

def _refuse_entities(data: bytes) -> None:
    """A definition declares no entities; one that does is either broken or an
    expansion attack."""
    parser = expat.ParserCreate()

    def refuse(*_args):
        raise ProfileError("The file declares XML entities, which a fixture definition never needs")

    parser.EntityDeclHandler = refuse
    try:
        parser.Parse(data, True)
    except ProfileError:
        raise
    except (expat.ExpatError, ValueError, LookupError) as e:   # the last two: odd encodings
        raise ProfileError(f"Not well-formed XML: {e}") from None


def _tag(element) -> str:
    return element.tag.split("}", 1)[-1]


def _int(value):
    """An int when *value* plainly is one, else *value* for validate() to report."""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"\s*-?\d+\s*", value):
        return int(value)
    return value


def _read_capability(element) -> dict:
    aliases = []
    for child in element:
        if _tag(child) == "Alias":
            aliases.append({"mode": child.get("Mode", ""), "channel": child.get("Channel", ""),
                            "with": child.get("With", "")})
    name = element.text or ""
    if aliases:
        # The name is the text before the <Alias> children, with their
        # indent around it (QLC+'s own, or another writer's, such as OFL).
        name = name[:-len(_ALIAS_INDENT)] if name.endswith(_ALIAS_INDENT) else name
        name = name.strip()
    return {
        "min": _int(element.get("Min")), "max": _int(element.get("Max")), "name": name,
        "preset": element.get("Preset"), "res1": element.get("Res1"), "res2": element.get("Res2"),
        "res": element.get("Res"), "color": element.get("Color"), "color2": element.get("Color2"),
        "aliases": aliases,
    }


def _read_channel(element) -> dict:
    channel = {
        "name": element.get("Name", ""), "default": _int(element.get("Default")),
        "preset": element.get("Preset"), "group": None, "byte": 0, "colour": None, "capabilities": [],
    }
    for child in element:
        tag = _tag(child)
        if tag == "Group":
            channel["group"] = (child.text or "").strip()
            channel["byte"] = _int(child.get("Byte", 0))
        elif tag == "Colour":
            channel["colour"] = (child.text or "").strip()
        elif tag == "Capability":
            channel["capabilities"].append(_read_capability(child))
    return channel


def _read_physical(element) -> dict:
    return {_tag(child): dict(child.attrib) for child in element if _tag(child) in PHYSICAL}


def _read_mode(element) -> dict:
    mode = {"name": element.get("Name", ""), "physical": None, "channels": [], "heads": []}
    numbered = []
    for child in element:
        tag = _tag(child)
        if tag == "Physical":
            mode["physical"] = _read_physical(child)
        elif tag == "Channel":
            number = _int(child.get("Number", 0))
            numbered.append((number if isinstance(number, int) else 0,
                             {"name": child.text or "", "acts_on": _int(child.get("ActsOn"))}))
        elif tag == "Head":
            mode["heads"].append([_int((c.text or "").strip()) for c in child if _tag(c) == "Channel"])
    mode["channels"] = [entry for _, entry in sorted(numbered, key=lambda pair: pair[0])]
    return mode


def parse(data: bytes) -> dict:
    """The profile in a .qxf file's bytes. Raises ProfileError when the bytes
    aren't a fixture definition; use validate() for whether it's a good one."""
    _refuse_entities(data)
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, ValueError, LookupError) as e:
        raise ProfileError(f"Not well-formed XML: {e}") from None
    if _tag(root) != "FixtureDefinition":
        raise ProfileError(f"Not a fixture definition: the root element is <{_tag(root)}>")
    profile = {"creator": None, "manufacturer": "", "model": "", "type": "", "channels": [], "modes": [],
               "physical": None}
    for child in root:
        tag = _tag(child)
        if tag == "Creator":
            fields = {_tag(c).lower(): c.text or "" for c in child}
            profile["creator"] = {key: fields.get(key, "") for key in DEFAULT_CREATOR}
        elif tag in ("Manufacturer", "Model", "Type"):
            profile[tag.lower()] = child.text or ""
        elif tag == "Channel":
            profile["channels"].append(_read_channel(child))
        elif tag == "Mode":
            profile["modes"].append(_read_mode(child))
        elif tag == "Physical":
            profile["physical"] = _read_physical(child)
    return profile


# ---------------------------------------------------------------------------
# Taking a profile from JSON
# ---------------------------------------------------------------------------

def _obj(value, where: str) -> dict:
    if not isinstance(value, dict):
        raise ProfileError(f"{where} must be an object")
    return value


def _list(value, where: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ProfileError(f"{where} must be a list")
    return value


def _text(value, where: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ProfileError(f"{where} must be text")
    return value


def _opt(value, where: str) -> str | None:
    return _text(value, where) or None


def _physical(value, where: str) -> dict | None:
    if not value:
        return None
    result = {}
    for element, attrs in _obj(value, where).items():
        if element not in PHYSICAL or attrs is None:
            continue
        required, optional = PHYSICAL[element]
        # A required attribute may be empty (QLC+ writes Bulb Type=""); an
        # empty optional one means "not given".
        result[element] = {key: str(val) for key, val in _obj(attrs, f"{where}.{element}").items()
                           if val is not None and (key in required or (key in optional and str(val) != ""))}
    return {element: attrs for element, attrs in result.items() if attrs} or None


def normalize(data) -> dict:
    """A profile with every key present and unknown ones dropped. Raises
    ProfileError for the wrong shape; wrong *values* are left for validate()."""
    data = _obj(data, "profile")
    creator = data.get("creator")
    if creator:
        creator = {key: _text(_obj(creator, "creator").get(key), f"creator.{key}") for key in DEFAULT_CREATOR}
    channels = []
    for i, raw in enumerate(_list(data.get("channels"), "channels")):
        where = f"channels[{i}]"
        raw = _obj(raw, where)
        capabilities = []
        for j, cap in enumerate(_list(raw.get("capabilities"), f"{where}.capabilities")):
            cwhere = f"{where}.capabilities[{j}]"
            cap = _obj(cap, cwhere)
            aliases = []
            for alias in _list(cap.get("aliases"), f"{cwhere}.aliases"):
                alias = _obj(alias, f"{cwhere}.aliases")
                aliases.append({key: _text(alias.get(key), f"{cwhere}.aliases.{key}")
                                for key in ("mode", "channel", "with")})
            capabilities.append({
                "min": _int(cap.get("min")), "max": _int(cap.get("max")),
                "name": _text(cap.get("name"), f"{cwhere}.name"),
                "preset": _opt(cap.get("preset"), f"{cwhere}.preset"),
                # Kept when empty: QLC+ writes Res1="" for a gobo with no picture.
                **{key: None if cap.get(key) is None else _text(cap[key], f"{cwhere}.{key}")
                   for key in ("res1", "res2", "res", "color", "color2")},
                "aliases": aliases,
            })
        default = raw.get("default")
        channels.append({
            "name": _text(raw.get("name"), f"{where}.name"),
            "default": None if default in (None, "") else _int(default),
            "preset": _opt(raw.get("preset"), f"{where}.preset"),
            "group": _opt(raw.get("group"), f"{where}.group"),
            "byte": _int(raw.get("byte") or 0),
            "colour": _opt(raw.get("colour"), f"{where}.colour"),
            "capabilities": capabilities,
        })
    modes = []
    for i, raw in enumerate(_list(data.get("modes"), "modes")):
        where = f"modes[{i}]"
        raw = _obj(raw, where)
        entries = []
        for entry in _list(raw.get("channels"), f"{where}.channels"):
            if isinstance(entry, str):
                entry = {"name": entry}
            entry = _obj(entry, f"{where}.channels")
            acts_on = entry.get("acts_on")
            entries.append({"name": _text(entry.get("name"), f"{where}.channels.name"),
                            "acts_on": None if acts_on in (None, "") else _int(acts_on)})
        modes.append({
            "name": _text(raw.get("name"), f"{where}.name"),
            "physical": _physical(raw.get("physical"), f"{where}.physical"),
            "channels": entries,
            "heads": [[_int(n) for n in _list(head, f"{where}.heads")]
                      for head in _list(raw.get("heads"), f"{where}.heads")],
        })
    return {
        "creator": creator or None,
        "manufacturer": _text(data.get("manufacturer"), "manufacturer").strip(),
        "model": _text(data.get("model"), "model").strip(),
        "type": _text(data.get("type"), "type"),
        "channels": channels,
        "modes": modes,
        "physical": _physical(data.get("physical"), "physical"),
    }


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _issue(level: str, where: str, message: str) -> dict:
    return {"level": level, "where": where, "message": message}


def errors(issues: list) -> list:
    return [issue for issue in issues if issue["level"] == "error"]


def _is_dmx(value) -> bool:
    return isinstance(value, int) and 0 <= value <= 255


def _walk_strings(value, where: str):
    if isinstance(value, str):
        yield where, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _walk_strings(item, f"{where}.{key}" if where else key)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from _walk_strings(item, f"{where}[{i}]")


def _check_capabilities(channel: dict, where: str, label: str, found: list) -> None:
    good = []
    for j, cap in enumerate(channel["capabilities"]):
        cwhere = f"{where}.capabilities[{j}]"
        low, high = cap["min"], cap["max"]
        if not _is_dmx(low) or not _is_dmx(high):
            found.append(_issue("error", cwhere, f"{label}: range {low}–{high} must be whole numbers from 0 to 255"))
        elif low > high:
            found.append(_issue("error", cwhere, f"{label}: range {low}–{high} starts after it ends"))
        else:
            good.append((low, high, j, cap))
        if not cap["name"].strip():
            found.append(_issue("warning", cwhere, f"{label}: range {low}–{high} has no description"))
        if cap["preset"] and cap["preset"] not in CAPABILITY_PRESETS:
            found.append(_issue("error", cwhere, f"{label}: unknown capability preset \"{cap['preset']}\""))
        _check_resources(cap, cwhere, f"{label}: range {low}–{high}", found)
    reach = None
    for low, high, j, cap in sorted(good, key=lambda item: (item[0], item[1])):
        if reach and low <= reach[1]:
            found.append(_issue(
                "error", f"{where}.capabilities[{j}]",
                f"{label}: range {low}–{high} (\"{cap['name']}\") overlaps {reach[0]}–{reach[1]} (\"{reach[2]}\")"))
        if reach is None or high > reach[1]:
            reach = (low, high, cap["name"])


def _check_resources(cap: dict, where: str, label: str, found: list) -> None:
    """Res1 and Res2 against what the preset keeps (see RESOURCES). QLC+
    reads a colour it can't parse, or text where a number goes, as nothing."""
    kind = RESOURCES.get(cap["preset"], {}).get("kind")
    given = [key for key in ("res1", "res2") if cap[key]]
    if kind in ("color", "colors"):
        wanted = (("res1", "colour"), ("res2", "second colour"))[:2 if kind == "colors" else 1]
        for key, what in wanted:
            if not cap[key]:
                found.append(_issue("warning", where, f"{label} has no {what}"))
            elif qt_colour(cap[key]) is None:
                found.append(_issue("error", where, f"{label}: QLC+ can't read {what} \"{cap[key]}\"; use #RRGGBB"))
            elif not is_colour(cap[key]):
                found.append(_issue("warning", where, f"{label}: {what} \"{cap[key]}\" isn't #RRGGBB; "
                                                      f"QLC+ reads it as {qt_colour(cap[key])}"))
    elif kind in ("value", "range"):
        what = "frequency" if RESOURCES[cap["preset"]]["units"] == "Hz" else "number of faces"
        wanted = (("res1", f"lowest {what}"), ("res2", f"highest {what}")) if kind == "range" else (("res1", what),)
        for key, what in wanted:
            if not cap[key]:
                found.append(_issue("warning", where, f"{label} has no {what}"))
            elif not _is_number(cap[key]):
                found.append(_issue("error", where, f"{label}: {what} \"{cap[key]}\" must be a number"))
            elif float(cap[key]) < 0:
                found.append(_issue("warning", where, f"{label}: {what} \"{cap[key]}\" is below 0"))
    elif kind == "picture":
        if cap["res1"] and re.match(r"([A-Za-z]:)?[\\/]", cap["res1"]):
            found.append(_issue("warning", where,
                                f"{label}: an image outside QLC+'s gobo folder only shows on this computer"))
    keeps = {"colors": 2, "range": 2, None: 0}.get(kind, 1)
    ignored = [key for key in given if int(key[-1]) > keeps]
    if ignored:
        found.append(_issue("warning", where,
                            f"{label}: QLC+ ignores {' and '.join(k.title() for k in ignored)} "
                            f"with {'no preset' if not cap['preset'] else 'the ' + cap['preset'] + ' preset'}"))
    for key in ("color", "color2"):    # the old way of giving colours, still read
        if cap[key] and qt_colour(cap[key]) is None:
            found.append(_issue("warning", where, f"{label}: QLC+ can't read colour \"{cap[key]}\", so ignores it"))


def _plain_intensity(channel: dict) -> bool:
    """A master dimmer: the one kind of channel QLC+ lets heads share."""
    if channel["preset"]:
        return channel["preset"] in ("IntensityMasterDimmer", "IntensityDimmer")
    return channel["group"] in (None, "Intensity") and not channel["colour"] and channel["byte"] == 0


def _check_heads(mode: dict, defined: dict, where: str, label: str, found: list) -> None:
    count = len(mode["channels"])
    sharing: dict = {}
    for h, head in enumerate(mode["heads"]):
        hwhere = f"{where}.heads[{h}]"
        if not head or any(not (isinstance(n, int) and 0 <= n < count) for n in head):
            found.append(_issue("error", hwhere, f"{label}: head {h + 1} must list channels of the mode"))
            continue
        if len(set(head)) != len(head):
            found.append(_issue("warning", hwhere,
                                f"{label}: head {h + 1} lists a channel twice; QLC+ ignores the repeat"))
        for n in set(head):
            sharing.setdefault(n, []).append(h + 1)
    for n, heads in sorted(sharing.items()):
        channel = defined.get(mode["channels"][n]["name"])
        if len(heads) > 1 and channel is not None and not _plain_intensity(channel):
            found.append(_issue(
                "warning", f"{where}.heads",
                f"{label}: channel {n + 1} (\"{channel['name']}\") is in heads "
                f"{', '.join(map(str, heads))}; QLC+'s own editor shares only a master dimmer between heads"))
    if len(mode["heads"]) == 1:
        found.append(_issue("warning", f"{where}.heads",
                            f"{label} has a single head; QLC+ treats a mode without heads as one head"))


def _layout_size(physical: dict | None) -> tuple | None:
    """(width, height) of a physical block's Layout, if both are given and
    positive whole numbers."""
    layout = (physical or {}).get("Layout") or {}
    try:
        width, height = int(layout["Width"].strip()), int(layout["Height"].strip())
    except (KeyError, ValueError, AttributeError):
        return None
    return (width, height) if width > 0 and height > 0 else None


def _check_layout(profile: dict, mode: dict, where: str, label: str, found: list) -> None:
    """A pixel matrix should have a cell for each head. A mode without
    physical data of its own uses the fixture's Layout."""
    own = mode["physical"] is not None
    size = _layout_size(mode["physical"] if own else profile["physical"])
    heads = len(mode["heads"]) or 1
    if size and size[0] * size[1] != heads:
        source = "its own Layout" if own else "the fixture's Layout"
        found.append(_issue("warning", f"{where}.physical" if own else "physical",
                            f"{label}: {source} is {size[0]} × {size[1]} = {size[0] * size[1]} pixels, "
                            f"but the mode has {heads} head{'s' if heads != 1 else ''}"))


def _check_aliases(profile: dict, found: list) -> None:
    """An alias swaps one of a mode's channels for another while the range is
    set. QLC+ does it only for a channel with an Alias range, in that mode."""
    names = {channel["name"] for channel in profile["channels"]}
    modes = {mode["name"]: {entry["name"] for entry in mode["channels"]} for mode in profile["modes"]}
    for i, channel in enumerate(profile["channels"]):
        label = f"Channel \"{channel['name']}\""
        any_alias = False
        for j, cap in enumerate(channel["capabilities"]):
            where = f"channels[{i}].capabilities[{j}]"
            rlabel = f"{label}: range {cap['min']}–{cap['max']}"
            for alias in cap["aliases"]:
                any_alias = True
                in_mode = modes.get(alias["mode"])
                problem = None
                if in_mode is None:
                    problem = f"names mode \"{alias['mode']}\", which doesn't exist"
                elif channel["name"] not in in_mode:
                    problem = f"never applies: the channel isn't in mode \"{alias['mode']}\""
                elif alias["channel"] not in in_mode:
                    problem = f"swaps out \"{alias['channel']}\", which isn't in mode \"{alias['mode']}\""
                elif alias["with"] not in names:
                    problem = f"swaps in \"{alias['with']}\", which isn't defined"
                elif alias["with"] in in_mode and alias["with"] != alias["channel"]:   # same: puts it back
                    problem = f"swaps in \"{alias['with']}\", which mode \"{alias['mode']}\" already has"
                if problem:
                    found.append(_issue("warning", where, f"{rlabel}: an alias {problem}"))
        if any_alias and not any(cap["preset"] == "Alias" for cap in channel["capabilities"]):
            found.append(_issue("warning", f"channels[{i}]",
                                f"{label}: QLC+ swaps channels only when a range has the Alias preset"))


def _check_physical(physical: dict, where: str, label: str, found: list) -> None:
    for element in PHYSICAL_REQUIRED:
        if element not in physical:
            found.append(_issue("error", where, f"{label}: {element} is missing"))
    for element, attrs in physical.items():
        for key in PHYSICAL[element][0]:
            if key not in attrs:
                found.append(_issue("error", f"{where}.{element}", f"{label}: {element} {key} is missing"))
        for key, value in attrs.items():
            # QLC+ itself writes 0 for sizes it doesn't know, though its schema
            # says they're positive; accept what it writes.
            if key in _WHOLE and not re.fullmatch(r"\+?\d+", value.strip()):
                found.append(_issue("error", f"{where}.{element}", f"{label}: {element} {key} must be a whole number"))
            elif key in _DECIMAL and not re.fullmatch(r"\+?(\d+(\.\d*)?|\.\d+)", value.strip()):
                found.append(_issue("error", f"{where}.{element}", f"{label}: {element} {key} must be a number"))
            elif key == "DmxConnector" and value not in CONNECTORS:
                found.append(_issue("error", f"{where}.{element}", f"{label}: unknown DMX connector \"{value}\""))


def validate(profile: dict) -> list:
    """Everything wrong with a normalized or parsed profile, as
    ``{"level": "error"|"warning", "where", "message"}``."""
    found: list = []
    for where, text in _walk_strings(profile, ""):
        if _XML_ILLEGAL.search(text):
            found.append(_issue("error", where, f"{where} contains characters XML can't hold"))
    if not profile["manufacturer"].strip():
        found.append(_issue("error", "manufacturer", "Manufacturer is required"))
    if not profile["model"].strip():
        found.append(_issue("error", "model", "Model is required"))
    if profile["type"] not in TYPES:
        found.append(_issue("error", "type", f"Unknown fixture type \"{profile['type']}\""))

    names: set = set()
    if not profile["channels"]:
        found.append(_issue("error", "channels", "Add at least one channel"))
    for i, channel in enumerate(profile["channels"]):
        where = f"channels[{i}]"
        name = channel["name"]
        label = f"Channel \"{name}\""
        if not name.strip():
            found.append(_issue("error", where, f"Channel {i + 1} has no name"))
        elif name in names:
            found.append(_issue("error", where, f"Two channels are called \"{name}\"; channel names must be unique"))
        names.add(name)
        if channel["default"] is not None and not _is_dmx(channel["default"]):
            found.append(_issue("error", where, f"{label}: default must be 0–255"))
        if channel["preset"] and channel["preset"] not in CHANNEL_PRESETS:
            found.append(_issue("error", where, f"{label}: unknown preset \"{channel['preset']}\""))
        if channel["group"] is not None and channel["group"] not in GROUPS:
            found.append(_issue("error", where, f"{label}: unknown group \"{channel['group']}\""))
        elif channel["group"] is None and not channel["preset"]:
            found.append(_issue("warning", where, f"{label}: no group, so QLC+ treats it as Intensity"))
        if channel["byte"] not in (0, 1):
            found.append(_issue("error", where, f"{label}: byte must be 0 (coarse) or 1 (fine)"))
        if channel["colour"] and channel["colour"] not in COLOURS:
            found.append(_issue("error", where, f"{label}: unknown colour \"{channel['colour']}\""))
        _check_capabilities(channel, where, label, found)

    defined = {channel["name"]: channel for channel in reversed(profile["channels"])}   # the first of a name
    mode_names: set = set()
    if not profile["modes"]:
        found.append(_issue("error", "modes", "Add at least one mode"))
    for i, mode in enumerate(profile["modes"]):
        where = f"modes[{i}]"
        name = mode["name"]
        label = f"Mode \"{name}\""
        if not name.strip():
            found.append(_issue("error", where, f"Mode {i + 1} has no name"))
        elif name in mode_names:
            found.append(_issue("error", where, f"Two modes are called \"{name}\"; mode names must be unique"))
        mode_names.add(name)
        count = len(mode["channels"])
        if not count:
            found.append(_issue("error", where, f"{label} has no channels"))
        elif count > 512:
            found.append(_issue("error", where, f"{label} has more channels than a DMX universe"))
        used: set = set()
        for j, entry in enumerate(mode["channels"]):
            ewhere = f"{where}.channels[{j}]"
            if entry["name"] not in names:
                found.append(_issue("error", ewhere,
                                    f"{label}: channel {j + 1} is \"{entry['name']}\", which isn't defined"))
            elif entry["name"] in used:
                found.append(_issue("error", ewhere, f"{label}: \"{entry['name']}\" is in the mode twice"))
            used.add(entry["name"])
            acts_on = entry["acts_on"]
            if acts_on is not None and not (isinstance(acts_on, int) and 0 <= acts_on < count):
                found.append(_issue("error", ewhere, f"{label}: channel {j + 1} acts on a channel not in the mode"))
            elif acts_on == j:
                found.append(_issue("warning", ewhere, f"{label}: channel {j + 1} acts on itself; leave it blank"))
        _check_heads(mode, defined, where, label, found)
        _check_layout(profile, mode, where, label, found)
        if mode["physical"] is not None:
            _check_physical(mode["physical"], f"{where}.physical", label, found)

    _check_aliases(profile, found)

    if profile["physical"] is not None:
        _check_physical(profile["physical"], "physical", "Physical", found)
    return found


# ---------------------------------------------------------------------------
# Writing XML, laid out as QLC+ lays it out
# ---------------------------------------------------------------------------

def _escape(value, attribute: bool = False) -> str:
    text = str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = text.replace('"', "&quot;").replace("\r", "&#13;")
    if attribute:
        text = text.replace("\n", "&#10;").replace("\t", "&#9;")
    return text


def _attrs(pairs) -> str:
    return "".join(f' {key}="{_escape(value, True)}"' for key, value in pairs if value is not None)


def _leaf(depth: int, tag: str, attrs=(), text=None) -> str:
    pad = " " * depth
    if text is None or str(text) == "":
        return f"{pad}<{tag}{_attrs(attrs)}/>"
    return f"{pad}<{tag}{_attrs(attrs)}>{_escape(text)}</{tag}>"


def _block(depth: int, tag: str, attrs, children: list) -> list:
    pad = " " * depth
    if not children:
        return [f"{pad}<{tag}{_attrs(attrs)}/>"]
    return [f"{pad}<{tag}{_attrs(attrs)}>", *children, f"{pad}</{tag}>"]


def _write_capability(cap: dict) -> list:
    attrs = (("Min", cap["min"]), ("Max", cap["max"]), ("Preset", cap["preset"]), ("Res", cap["res"]),
             ("Color", cap["color"]), ("Color2", cap["color2"]), ("Res1", cap["res1"]), ("Res2", cap["res2"]))
    if not cap["aliases"]:
        return [_leaf(2, "Capability", attrs, cap["name"])]
    aliases = [_leaf(3, "Alias", (("Mode", a["mode"]), ("Channel", a["channel"]), ("With", a["with"])))
               for a in cap["aliases"]]
    return [f"  <Capability{_attrs(attrs)}>{_escape(cap['name'])}", *aliases, "  </Capability>"]


def _write_channel(channel: dict) -> list:
    children = []
    if channel["group"] is not None:
        children.append(_leaf(2, "Group", (("Byte", channel["byte"]),), channel["group"]))
    if channel["colour"]:
        children.append(_leaf(2, "Colour", text=channel["colour"]))
    for cap in channel["capabilities"]:
        children.extend(_write_capability(cap))
    attrs = (("Name", channel["name"]), ("Default", channel["default"]), ("Preset", channel["preset"]))
    return _block(1, "Channel", attrs, children)


def _write_physical(depth: int, physical: dict) -> list:
    children = []
    for element, (required, optional) in PHYSICAL.items():
        if element in physical:
            attrs = physical[element]
            children.append(_leaf(depth + 1, element, [(key, attrs.get(key)) for key in required + optional]))
    return _block(depth, "Physical", (), children)


def _write_mode(mode: dict) -> list:
    children = []
    if mode["physical"] is not None:
        children.extend(_write_physical(2, mode["physical"]))
    for number, entry in enumerate(mode["channels"]):
        children.append(_leaf(2, "Channel", (("Number", number), ("ActsOn", entry["acts_on"])), entry["name"]))
    for head in mode["heads"]:
        children.extend(_block(2, "Head", (), [_leaf(3, "Channel", text=n) for n in head]))
    return _block(1, "Mode", (("Name", mode["name"]),), children)


def serialize(profile: dict) -> bytes:
    """The .qxf file for a profile. QLC+ refuses a file without the DOCTYPE."""
    creator = profile["creator"] or DEFAULT_CREATOR
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', "<!DOCTYPE FixtureDefinition>",
             f'<FixtureDefinition xmlns="{NAMESPACE}">']
    lines.extend(_block(1, "Creator", (), [
        _leaf(2, key.title(), text=creator[key]) for key in ("name", "version", "author")]))
    for key in ("manufacturer", "model", "type"):
        lines.append(_leaf(1, key.title(), text=profile[key]))
    for channel in profile["channels"]:
        lines.extend(_write_channel(channel))
    for mode in profile["modes"]:
        lines.extend(_write_mode(mode))
    if profile["physical"] is not None:
        lines.extend(_write_physical(1, profile["physical"]))
    lines.append("</FixtureDefinition>")
    return ("\n".join(lines) + "\n").encode("utf-8")


# ---------------------------------------------------------------------------
# Naming
# ---------------------------------------------------------------------------

def file_name(manufacturer: str, model: str) -> str:
    """QLC+'s own naming, Manufacturer-Model.qxf, safe on every filesystem."""
    stem = "-".join(re.sub(r'[\x00-\x1f\\/:*?"<>|]+', " ", f"{manufacturer} {model}").split())
    stem = stem.lstrip(".-").encode("utf-8")[:180].decode("utf-8", errors="ignore")
    return f"{stem or 'fixture'}.qxf"
