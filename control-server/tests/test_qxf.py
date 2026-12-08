"""qxf.py: reading, writing and validating QLC+ fixture definitions."""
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
