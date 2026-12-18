"""qxf.py: reading, writing and validating QLC+ fixture definitions."""
import difflib
import json
from pathlib import Path

import fixture_definitions
import pytest
import qxf

SAMPLES = sorted((Path(__file__).parent / "fixtures" / "qxf").glob("*.qxf"))


def _profile(**changes) -> dict:
    return qxf.normalize({
        "manufacturer": "Acme", "model": "Par", "type": "Color Changer",
        "channels": [
            {"name": "Dimmer", "preset": "IntensityDimmer"},
            {"name": "Strobe", "group": "Shutter", "capabilities": [
                {"min": 0, "max": 15, "name": "Open"}, {"min": 16, "max": 255, "name": "Strobe"}]},
        ],
        "modes": [{"name": "2ch", "channels": ["Dimmer", "Strobe"]}],
        **changes,
    })


def _errors(profile: dict) -> list:
    return [e["message"] for e in qxf.errors(qxf.validate(profile))]


def test_samples_are_there():
    assert {p.name for p in SAMPLES} >= {
        "Chauvet-SlimPAR-56.qxf", "Chauvet-SlimPAR-Pro-H-USB.qxf", "Chauvet-SlimPAR-Pro-W-USB.qxf"}


@pytest.mark.parametrize("path", SAMPLES, ids=lambda p: p.stem)
def test_real_definition_round_trips_byte_for_byte(path):
    data = path.read_bytes()
    profile = qxf.parse(data)
    assert qxf.serialize(profile) == data
    assert _errors(profile) == []


@pytest.mark.parametrize("path", SAMPLES, ids=lambda p: p.stem)
def test_round_trip_through_the_api_shape(path):
    data = path.read_bytes()
    over_the_wire = json.loads(json.dumps(qxf.parse(data)))
    assert qxf.serialize(qxf.normalize(over_the_wire)) == data


def test_parses_the_slimpar_56():
    profile = qxf.parse((SAMPLES[0].parent / "Chauvet-SlimPAR-56.qxf").read_bytes())
    assert (profile["manufacturer"], profile["model"], profile["type"]) == ("Chauvet", "SlimPAR 56", "Color Changer")
    assert [m["name"] for m in profile["modes"]] == ["7-Ch", "3-Ch"]
    assert [c["name"] for c in profile["modes"][1]["channels"]] == ["Red", "Green", "Blue"]
    strobe = next(c for c in profile["channels"] if c["name"] == "Strobe")
    assert strobe["group"] == "Shutter" and strobe["capabilities"][1]["preset"] == "StrobeSlowToFast"
    assert profile["physical"]["Dimensions"]["Weight"] == "1.2"


def test_an_edit_survives_saving_and_reading_back():
    path = SAMPLES[0].parent / "Chauvet-SlimPAR-56.qxf"
    profile = qxf.parse(path.read_bytes())
    profile["channels"][3]["capabilities"][0]["name"] = 'Off <"quiet"> & dark'
    profile["modes"][1]["channels"].append({"name": "Dimmer", "acts_on": None})
    again = qxf.parse(qxf.serialize(qxf.normalize(profile)))
    assert again == profile


def test_new_profile_is_one_the_server_can_read(tmp_path):
    path = tmp_path / "new.qxf"
    path.write_bytes(qxf.serialize(_profile()))
    assert path.read_bytes().startswith(
        b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE FixtureDefinition>\n')
    definition = fixture_definitions._parse_qxf(path)
    assert definition.model == "Par"
    assert [c.role for c in definition.get_mode("2ch").channels] == ["dimmer", "strobe"]


def test_mode_order_comes_from_the_numbers():
    data = qxf.serialize(_profile())
    swapped = data.replace(b'Number="0">Dimmer', b'Number="9">Dimmer')
    assert [c["name"] for c in qxf.parse(swapped)["modes"][0]["channels"]] == ["Strobe", "Dimmer"]


def test_a_good_profile_has_no_issues():
    assert qxf.validate(_profile()) == []


@pytest.mark.parametrize("changes,expected", [
    ({"manufacturer": "  "}, "Manufacturer is required"),
    ({"type": "Toaster"}, "Unknown fixture type"),
    ({"channels": []}, "Add at least one channel"),
    ({"modes": []}, "Add at least one mode"),
    ({"channels": [{"name": "A", "group": "Beam"}, {"name": "A", "group": "Beam"}],
      "modes": [{"name": "m", "channels": ["A"]}]}, "channel names must be unique"),
    ({"modes": [{"name": "m", "channels": ["Dimmer", "Ghost"]}]}, "\"Ghost\", which isn't defined"),
    ({"modes": [{"name": "m", "channels": ["Dimmer", "Dimmer"]}]}, "is in the mode twice"),
    ({"modes": [{"name": "m", "channels": []}]}, "has no channels"),
    ({"modes": [{"name": "m", "channels": ["Dimmer"]}, {"name": "m", "channels": ["Dimmer"]}]},
     "mode names must be unique"),
    ({"modes": [{"name": "m", "channels": ["Dimmer"], "heads": [[1]]}]}, "head 1 must list channels"),
    ({"physical": {"Bulb": {"Type": "LED", "Lumens": "many", "ColourTemperature": "0"}}}, "Lumens must be"),
    ({"physical": {"Bulb": {"Type": "LED", "Lumens": "0", "ColourTemperature": "0"}}}, "Dimensions is missing"),
    ({"model": "Par\x00"}, "characters XML can't hold"),
])
def test_invalid_profiles_say_why(changes, expected):
    messages = _errors(_profile(**changes))
    assert any(expected in m for m in messages), messages


@pytest.mark.parametrize("ranges,expected", [
    ([(0, 127), (128, 255)], None),
    ([(0, 127), (127, 255)], "overlaps"),
    ([(0, 255), (10, 20)], "overlaps"),
    ([(0, 10), (200, 255), (5, 7)], "overlaps"),
    ([(0, 256)], "from 0 to 255"),
    ([(-1, 5)], "from 0 to 255"),
    ([("a", 5)], "from 0 to 255"),
    ([(9, 3)], "starts after it ends"),
])
def test_capability_ranges(ranges, expected):
    channels = [{"name": "Dimmer", "group": "Intensity", "capabilities": [
        {"min": low, "max": high, "name": "x"} for low, high in ranges]}]
    messages = _errors(_profile(channels=channels, modes=[{"name": "m", "channels": ["Dimmer"]}]))
    if expected is None:
        assert messages == []
    else:
        assert any(expected in m for m in messages), messages


@pytest.mark.parametrize("field,value", [("preset", "Nope"), ("group", "Nope"), ("colour", "Beige"),
                                         ("default", 300), ("byte", 2)])
def test_channel_values_outside_the_schema(field, value):
    channels = [{"name": "Dimmer", "group": "Intensity", field: value}]
    assert _errors(_profile(channels=channels, modes=[{"name": "m", "channels": ["Dimmer"]}]))


@pytest.mark.parametrize("bad", [None, [], {"channels": {}}, {"channels": ["x"]}, {"manufacturer": 5},
                                 {"modes": [{"channels": [3]}]}])
def test_normalize_refuses_the_wrong_shape(bad):
    with pytest.raises(qxf.ProfileError):
        qxf.normalize(bad)


@pytest.mark.parametrize("data", [
    b"not xml",
    b"<Workspace/>",
    b'<?xml version="1.0" encoding="no-such-encoding"?><FixtureDefinition/>',
    b'<?xml version="1.0" encoding="shift_jis"?><FixtureDefinition/>',
    b'<!DOCTYPE FixtureDefinition [<!ENTITY a "aaaa">]><FixtureDefinition><Model>&a;</Model></FixtureDefinition>',
])
def test_parse_refuses_what_is_not_a_definition(data):
    with pytest.raises(qxf.ProfileError):
        qxf.parse(data)


@pytest.mark.parametrize("names,expected", [
    (("Chauvet", "SlimPAR Pro H USB"), "Chauvet-SlimPAR-Pro-H-USB.qxf"),
    (("../..", "etc/passwd"), "etc-passwd.qxf"),
    (("A:B", 'C"D'), "A-B-C-D.qxf"),
    (("", "..."), "fixture.qxf"),
])
def test_file_name_is_safe(names, expected):
    assert qxf.file_name(*names) == expected


# ---------------------------------------------------------------------------
# Heads, ActsOn and per-mode physical data (#342)
# ---------------------------------------------------------------------------

def _issues(profile: dict) -> list:
    return [(i["level"], i["message"]) for i in qxf.validate(profile)]


def _rgb(**mode) -> dict:
    channels = [{"name": "Dimmer", "group": "Intensity"}] + [
        {"name": f"{colour} {n}", "group": "Intensity", "colour": colour}
        for n in (1, 2) for colour in ("Red", "Green", "Blue")]
    return _profile(channels=channels, modes=[{"name": "m", "channels": [c["name"] for c in channels], **mode}])


def test_heads_and_acts_on_that_qlc_takes():
    profile = _rgb(heads=[[0, 1, 2, 3], [0, 4, 5, 6]])     # a master dimmer can be shared
    profile["modes"][0]["channels"][2]["acts_on"] = 1
    assert qxf.validate(profile) == []


@pytest.mark.parametrize("heads,level,expected", [
    ([[1, 2, 3], [4, 5, 9]], "error", "head 2 must list channels of the mode"),
    ([[1, 2, 3], []], "error", "head 2 must list channels of the mode"),
    ([[1, 2, 2, 3], [4, 5, 6]], "warning", "head 1 lists a channel twice; QLC+ ignores the repeat"),
    ([[1, 2, 3], [3, 4, 5, 6]], "warning", "channel 4 (\"Blue 1\") is in heads 1, 2; QLC+'s own editor shares only"),
    ([[1, 2, 3]], "warning", "has a single head"),
])
def test_heads_qlc_would_change_or_refuse(heads, level, expected):
    found = _issues(_rgb(heads=heads))
    assert any(lv == level and expected in m for lv, m in found), found


def test_acts_on():
    profile = _rgb()
    entries = profile["modes"][0]["channels"]
    entries[1]["acts_on"] = 1
    entries[2]["acts_on"] = 7
    found = _issues(profile)
    assert ("warning", 'Mode "m": channel 2 acts on itself; leave it blank') in found
    assert ("error", 'Mode "m": channel 3 acts on a channel not in the mode') in found


def test_a_modes_physical_data_is_checked_like_the_fixtures():
    profile = _rgb(physical={"Bulb": {"Type": "LED", "Lumens": "lots", "ColourTemperature": "0"}})
    messages = _errors(profile)
    assert 'Mode "m": Bulb Lumens must be a whole number' in messages
    assert 'Mode "m": Dimensions is missing' in messages


# ---------------------------------------------------------------------------
# Capability resources and aliases (#343)
# ---------------------------------------------------------------------------

def _cap(**cap) -> dict:
    """A profile whose one channel has a range with these fields."""
    return _profile(channels=[{"name": "Wheel", "group": "Colour", "capabilities": [
        {"min": 0, "max": 255, "name": "x", **cap}]}], modes=[{"name": "m", "channels": ["Wheel"]}])


@pytest.mark.parametrize("cap", [
    {"preset": "ColorMacro", "res1": "#ff8800"},
    {"preset": "ColorMacro", "res1": "#FF8800"},
    {"preset": "ColorDoubleMacro", "res1": "#ffffff", "res2": "#ff0000"},
    {"preset": "GoboMacro", "res1": "Others/open.svg"},
    {"preset": "GoboMacro", "res1": ""},                        # QLC+ writes this for no picture
    {"preset": "GoboShakeMacro", "res1": "Chauvet/gobo00001.svg"},
    {"preset": "GenericPicture", "res1": "Others/rainbow.png"},
    {"preset": "StrobeFrequency", "res1": "2.5"},
    {"preset": "StrobeFreqRange", "res1": "0.3", "res2": "30"},
    {"preset": "PrismEffectOn", "res1": "3"},
    {"preset": "SlowToFast"},
])
def test_resources_qlc_takes(cap):
    assert qxf.validate(_cap(**cap)) == []


@pytest.mark.parametrize("cap,level,expected", [
    ({"preset": "ColorMacro", "res1": "bogus"}, "error", 'QLC+ can\'t read colour "bogus"; use #RRGGBB'),
    ({"preset": "ColorMacro", "res1": "#12345"}, "error", "QLC+ can't read colour"),
    ({"preset": "ColorDoubleMacro", "res1": "#ffffff", "res2": "#12345g"}, "error",
     'QLC+ can\'t read second colour "#12345g"'),
    ({"preset": "ColorMacro", "res1": "red"}, "warning", 'colour "red" isn\'t #RRGGBB; QLC+ reads it as #ff0000'),
    ({"preset": "ColorMacro", "res1": "#f80"}, "warning", "QLC+ reads it as #ff8800"),
    ({"preset": "ColorMacro"}, "warning", "range 0–255 has no colour"),
    ({"preset": "ColorDoubleMacro", "res1": "#ffffff"}, "warning", "has no second colour"),
    ({"preset": "ColorMacro", "res1": "#ffffff", "res2": "#000000"}, "warning",
     "QLC+ ignores Res2 with the ColorMacro preset"),
    ({"preset": "StrobeFrequency", "res1": "fast"}, "error", 'frequency "fast" must be a number'),
    ({"preset": "StrobeFreqRange", "res1": "1", "res2": "-5"}, "warning", 'highest frequency "-5" is below 0'),
    ({"preset": "PrismEffectOn", "res1": "three"}, "error", 'number of faces "three" must be a number'),
    ({"preset": "StrobeFreqRange", "res1": "1"}, "warning", "has no highest frequency"),
    ({"preset": "PrismEffectOn"}, "warning", "has no number of faces"),
    ({"preset": "GoboMacro", "res1": "/home/me/gobo.png"}, "warning", "only shows on this computer"),
    ({"res1": "#ff0000"}, "warning", "QLC+ ignores Res1 with no preset"),
    ({"preset": "ShutterOpen", "res1": "1", "res2": "2"}, "warning", "ignores Res1 and Res2 with the ShutterOpen"),
    ({"color": "bleu"}, "warning", "QLC+ can't read colour \"bleu\", so ignores it"),
])
def test_resources_qlc_would_lose_or_ignore(cap, level, expected):
    found = _issues(_cap(**cap))
    assert any(lv == level and expected in m for lv, m in found), found
    if level == "warning":
        assert qxf.errors(qxf.validate(_cap(**cap))) == []      # still saves


@pytest.mark.parametrize("value,saved", [
    ("#ff8800", "#ff8800"), ("#FF8800", "#ff8800"), ("#f80", "#ff8800"), ("#80ff8800", "#ff8800"),
    ("#fff000fff", "#ff00ff"), ("#ffff00008000", "#ff0080"), ("#123456789", "#124578"),
    ("red", "#ff0000"), ("Light Blue", "#add8e6"), ("transparent", "#000000"),
    ("", None), ("bogus", None), ("#12345", None), ("#ggg", None), ("ff8800", None), (None, None),
])
def test_qt_colour_reads_what_qcolor_reads(value, saved):
    assert qxf.qt_colour(value) == saved


def test_qt_colour_names_are_qts():
    assert len(qxf.QT_COLOUR_NAMES) == 148
    assert (qxf.QT_COLOUR_NAMES["teal"], qxf.QT_COLOUR_NAMES["grey"], qxf.QT_COLOUR_NAMES["gray"]) == (
        "#008080", "#808080", "#808080")
    assert all(qxf.is_colour(v) for v in qxf.QT_COLOUR_NAMES.values())


def _aliased(*aliases, preset="Alias") -> dict:
    """Mode "a" has Mode, Red and Green; "b" leaves Mode out. Speed is in neither."""
    channels = [{"name": name, "group": "Intensity"} for name in ("Red", "Green", "Speed")]
    channels.insert(0, {"name": "Mode", "group": "Effect", "capabilities": [
        {"min": 0, "max": 127, "name": "Manual"},
        {"min": 128, "max": 255, "name": "Auto", "preset": preset,
         "aliases": [dict(zip(("mode", "channel", "with"), alias, strict=True)) for alias in aliases]}]})
    return _profile(channels=channels, modes=[{"name": "a", "channels": ["Mode", "Red", "Green"]},
                                              {"name": "b", "channels": ["Red", "Green"]}])


def test_an_alias_qlc_applies():
    assert qxf.validate(_aliased(("a", "Red", "Speed"), ("a", "Green", "Speed"))) == []
    # Swapping a channel for itself puts it back after another range swapped it out
    assert qxf.validate(_aliased(("a", "Red", "Red"))) == []


@pytest.mark.parametrize("alias,expected", [
    (("c", "Red", "Speed"), 'an alias names mode "c", which doesn\'t exist'),
    (("b", "Red", "Speed"), 'an alias never applies: the channel isn\'t in mode "b"'),
    (("a", "Speed", "Red"), 'an alias swaps out "Speed", which isn\'t in mode "a"'),
    (("a", "Red", "Ghost"), 'an alias swaps in "Ghost", which isn\'t defined'),
    (("a", "Red", "Green"), 'an alias swaps in "Green", which mode "a" already has'),
])
def test_aliases_qlc_cannot_apply(alias, expected):
    found = _issues(_aliased(alias))
    assert any(lv == "warning" and expected in m for lv, m in found), found
    assert qxf.errors(qxf.validate(_aliased(alias))) == []


def test_aliases_need_an_alias_range_on_the_channel():
    found = _issues(_aliased(("a", "Red", "Speed"), preset=None))
    assert ("warning", 'Channel "Mode": QLC+ swaps channels only when a range has the Alias preset') in found


def test_resource_kinds_cover_qlcs_resource_presets():
    assert set(qxf.RESOURCES) <= set(qxf.CAPABILITY_PRESETS)
    kinds = {preset: entry["kind"] for preset, entry in qxf.RESOURCES.items()}
    assert kinds["ColorMacro"] == "color" and kinds["ColorDoubleMacro"] == "colors"
    assert kinds["GoboShakeMacro"] == "picture" and kinds["PulseFreqRange"] == "range"
    assert qxf.RESOURCES["PrismEffectOn"] == {"kind": "value", "units": "Faces"}


# ---------------------------------------------------------------------------
# A save changes what was edited and nothing else
# ---------------------------------------------------------------------------

def _save_edited(name: str, edit) -> tuple:
    """(lines removed, lines added) when the editor loads a sample, makes
    *edit* and saves, both ways through JSON as over the API."""
    data = (SAMPLES[0].parent / name).read_bytes()
    profile = json.loads(json.dumps(qxf.parse(data)))
    edit(profile)
    saved = qxf.serialize(qxf.normalize(json.loads(json.dumps(profile))))
    assert qxf.parse(saved) == profile
    assert qxf.errors(qxf.validate(qxf.parse(saved))) == []
    diff = list(difflib.ndiff(data.decode().splitlines(), saved.decode().splitlines()))
    return [line[2:].strip() for line in diff if line[:1] == "-"], [line[2:].strip() for line in diff if line[:1] == "+"]


def _channel(profile: dict, name: str) -> dict:
    return next(c for c in profile["channels"] if c["name"] == name)


def _mode(profile: dict, name: str) -> dict:
    return next(m for m in profile["modes"] if m["name"] == name)


def test_saving_a_new_colour_changes_that_range_only():
    def edit(p):
        _channel(p, "Color")["capabilities"][3]["res2"] = "#ff8800"
    assert _save_edited("Varytec-Hero-Spot-90.qxf", edit) == (
        ['<Capability Min="23" Max="31" Preset="ColorDoubleMacro" Res1="#ff0000" Res2="#ffa500">Red/Orange</Capability>'],
        ['<Capability Min="23" Max="31" Preset="ColorDoubleMacro" Res1="#ff0000" Res2="#ff8800">Red/Orange</Capability>'])


def test_saving_a_gobo_and_a_frequency_changes_those_ranges_only():
    def edit(p):
        _channel(p, "Gobo 1")["capabilities"][1]["res1"] = "Others/rainbow.png"
        _channel(p, "Shutter")["capabilities"][1]["res2"] = "25"
    removed, added = _save_edited("Varytec-Hero-Spot-90.qxf", edit)
    assert added == [
        '<Capability Min="5" Max="250" Preset="StrobeFreqRange" Res1="0" Res2="25">Strobe 0-20Hz</Capability>',
        '<Capability Min="6" Max="21" Preset="GoboMacro" Res1="Others/rainbow.png">Gobo 1</Capability>']
    assert len(removed) == 2


def test_saving_heads_and_acts_on_changes_that_mode_only():
    def edit(p):
        mode = _mode(p, "22 Channel")
        mode["heads"].pop()
        mode["channels"][12]["acts_on"] = None
        mode["channels"][20]["acts_on"] = 21
    removed, added = _save_edited("American-DJ-WiFly-Bar-QA5.qxf", edit)
    assert removed == ['<Channel Number="12" ActsOn="0">Red 4</Channel>', '<Channel Number="20">Strobing</Channel>',
                       "<Head>", "<Channel>16</Channel>", "<Channel>17</Channel>", "<Channel>18</Channel>",
                       "<Channel>19</Channel>", "</Head>"]
    assert added == ['<Channel Number="12">Red 4</Channel>', '<Channel Number="20" ActsOn="21">Strobing</Channel>']


def test_saving_a_modes_physical_data_adds_or_removes_that_block_only():
    def drop(p):
        _mode(p, "11 Channel Mode")["physical"] = None
    removed, added = _save_edited("American-DJ-Inno-Scan-LED.qxf", drop)
    assert added == [] and removed[0] == "<Physical>" and removed[-1] == "</Physical>" and len(removed) == 7

    def override(p):
        _mode(p, "8 Channel Mode")["physical"] = {**p["physical"], "Bulb": {**p["physical"]["Bulb"], "Lumens": "900"}}
    removed, added = _save_edited("American-DJ-Inno-Scan-LED.qxf", override)
    assert removed == [] and added[0] == "<Physical>" and '<Bulb Type="LED" Lumens="900" ColourTemperature="0"/>' in added


def test_saving_an_alias_changes_that_range_only():
    def edit(p):
        cap = _channel(p, "Mode selection")["capabilities"][1]
        cap["aliases"][0]["with"] = "Program Speed"
        cap["aliases"].append({"mode": "8 Channel", "channel": "Strobing", "with": "Sound Sensivity"})
    removed, added = _save_edited("American-DJ-WiFly-Bar-QA5.qxf", edit)
    assert removed == ['<Alias Mode="8 Channel" Channel="Programs" With="Color Macros"/>']
    assert added == ['<Alias Mode="8 Channel" Channel="Programs" With="Program Speed"/>',
                     '<Alias Mode="8 Channel" Channel="Strobing" With="Sound Sensivity"/>']


def test_an_alias_capability_name_loses_another_writers_indent():
    """OFL writes the name on its own line before the <Alias> children."""
    import xml.etree.ElementTree as ET
    element = ET.fromstring('<Capability Min="0" Max="9">\n      Wide\n      '
                            '<Alias Mode="m" Channel="A" With="B"/>\n    </Capability>')
    assert qxf._read_capability(element)["name"] == "Wide"


_PHYS = {"Bulb": {"Type": "LED", "Lumens": "0", "ColourTemperature": "0"},
         "Dimensions": {"Weight": "1", "Width": "1", "Height": "1", "Depth": "1"},
         "Lens": {"Name": "Other", "DegreesMin": "0", "DegreesMax": "0"},
         "Focus": {"Type": "Fixed", "PanMax": "0", "TiltMax": "0"}}


def _bar(fixture_layout, mode_layout):
    """A 24-pixel bar with a mode that lights 8 of them."""
    channels = [{"name": f"R{i}", "preset": "IntensityRed"} for i in range(24)]
    heads = lambda n: [[i] for i in range(n)]  # noqa: E731
    fixture = {**_PHYS, **({"Layout": fixture_layout} if fixture_layout else {})}
    own = {**_PHYS, "Layout": mode_layout} if mode_layout else None
    return qxf.normalize({
        "manufacturer": "Acme", "model": "Bar", "type": "LED Bar (Pixels)", "channels": channels,
        "modes": [{"name": "24px", "channels": [c["name"] for c in channels], "heads": heads(24)},
                  {"name": "8px", "channels": [c["name"] for c in channels[:8]], "heads": heads(8),
                   "physical": own}],
        "physical": fixture})


def _layout_warnings(profile):
    return [w["message"] for w in qxf.validate(profile) if "Layout" in w["message"]]


def test_mode_layout_round_trips_and_matches_its_heads():
    profile = _bar({"Width": "24", "Height": "1"}, {"Width": "4", "Height": "2"})
    assert _layout_warnings(profile) == []
    again = qxf.parse(qxf.serialize(profile))
    assert again["modes"][1]["physical"]["Layout"] == {"Width": "4", "Height": "2"}
    assert again["physical"]["Layout"] == {"Width": "24", "Height": "1"}


def test_layout_that_misses_the_head_count_is_warned():
    # The mode copied the fixture's Layout, as "override this mode's physical data" does
    warned = _layout_warnings(_bar({"Width": "24", "Height": "1"}, {"Width": "24", "Height": "1"}))
    assert len(warned) == 1 and "8 heads" in warned[0] and "its own Layout" in warned[0]
    # A mode without data of its own uses the fixture's
    warned = _layout_warnings(_bar({"Width": "12", "Height": "2"}, None))
    assert len(warned) == 1 and "8 heads" in warned[0] and "fixture's Layout" in warned[0]


def test_layout_left_empty_is_not_written():
    profile = _bar({"Width": "", "Height": ""}, None)
    assert "Layout" not in (profile["physical"] or {})
    assert _layout_warnings(profile) == []
