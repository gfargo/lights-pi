"""palettes.py: kinds, validation, layering and which cues use a palette."""
import cue_stack as cs
import palettes as pl
import pytest

RGBW = {"dimmer": 0, "red": 1, "green": 2, "blue": 3, "white": 4, "strobe": 5, "brightness": [0]}
RGB_ONLY = {"red": 0, "green": 1, "blue": 2, "brightness": [0, 1, 2]}


@pytest.mark.parametrize("roles,count,kind,expected", [
    (RGBW, 7, "color", [1, 2, 3, 4]),
    (RGBW, 7, "intensity", [0]),
    (RGBW, 7, "look", [0, 1, 2, 3, 4, 5, 6]),
    (RGB_ONLY, 3, "intensity", [0, 1, 2]),      # no dimmer: brightness follows the colour channels
    ({"warm": 1, "cool": 2, "amber": 3, "dimmer": 0}, 9, "color", [1, 2, 3]),
])
def test_offsets_for_kind(roles, count, kind, expected):
    assert pl.offsets_for_kind(roles, count, kind) == expected


def test_normalize_and_patch():
    p, err = pl.normalize({"name": "  Warm   wash ", "kind": "color", "values": {2: 300, "3": -1},
                           "scope": {"groups": ["front", ""], "fixtures": ["2", "x", 2]}})
    assert err is None
    assert p == {"name": "Warm wash", "kind": "color", "scope": {"groups": ["front"], "fixtures": [2]},
                 "values": {"2": 255, "3": 0}, "note": ""}
    p["id"] = 4
    renamed, err = pl.normalize({"name": "Amber wash"}, existing=p)
    assert err is None and renamed["id"] == 4 and renamed["values"] == p["values"]


@pytest.mark.parametrize("raw,fragment", [
    ({"kind": "color", "values": {"1": 1}}, "name"),
    ({"name": "x", "kind": "gobo", "values": {"1": 1}}, "kind"),
    ({"name": "x", "values": {}}, "values"),
    ({"name": "x", "values": {"0": 1}}, "out of range"),
    ({"name": "x", "values": {"1": True}}, "number"),
    ("nope", "object"),
])
def test_rejections(raw, fragment):
    p, err = pl.normalize(raw)
    assert p is None and fragment in err


def test_find_layer_and_used_by():
    a = {"id": 1, "name": "Warm wash", "values": {"2": 255, "3": 100}}
    b = {"id": 2, "name": "Half front", "values": {"1": 128, "3": 50}}
    assert pl.find([a, b], "2") is b and pl.find([a, b], "warm WASH") is a and pl.find([a, b], "x") is None
    assert pl.layer([a, b]) == {"2": 255, "3": 50, "1": 128}
    stacks = [{"id": 9, "name": "Act 1", "cues": [
        {"id": "c1", "number": 1, "label": "Open", "look": {"palettes": ["1", "2"]}},
        {"id": "c2", "number": 2, "look": {"scene_id": "4"}},
        {"id": "c3", "number": 3, "look": {"palettes": ["warm wash"]}},
    ]}]
    users = pl.used_by(a, stacks)
    assert [u["cue"] for u in users] == [1, 3] and users[0]["stack"] == "Act 1"
    assert pl.public(b, stacks)["used_by"][0]["cue_id"] == "c1"


def test_cue_stack_accepts_palette_looks():
    def ms(v):
        return int(v) if v is not None else None

    cue, err = cs.normalize_cue({"number": 1, "palette": "Warm wash"}, ms)
    assert err is None and cue["look"] == {"palettes": ["Warm wash"]}
    cue, err = cs.normalize_cue({"number": 2, "look": {"palettes": ["1", 2, None]}}, ms)
    assert err is None and cue["look"] == {"palettes": ["1", "2"]}
    cue, err = cs.normalize_cue({"number": 3, "look": {"palettes": []}}, ms)
    assert cue is None and "palette" in err
