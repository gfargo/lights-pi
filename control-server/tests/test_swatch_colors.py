"""The per-fixture colours behind the swatch pickers: _scene_colors and
_palette_colors (the "colors" field of /api/scenes and /api/palettes)."""
import xml.etree.ElementTree as ET

from app import _chase_step_colors, _dominant_color, _palette_colors, _rgb_hex, _scene_colors

RGB_PAR = {"id": 0, "name": "Par", "universe": 0, "address": 0, "channels": 4}
RGB_PAR_2 = {"id": 1, "name": "Par 2", "universe": 0, "address": 7, "channels": 4}
WWA = {"id": 2, "name": "Wash", "universe": 0, "address": 20, "channels": 2}

ROLES = {
    0: ["dimmer", "red", "green", "blue"],
    1: ["dimmer", "red", "green", "blue"],
    2: ["warm", "cool"],
}


def info(fixture):
    return [{"offset": i, "role": r} for i, r in enumerate(ROLES[fixture["id"]])]


class TestRgbHex:
    def test_formats(self):
        assert _rgb_hex((255, 0, 16)) == "#ff0010"

    def test_clamps(self):
        assert _rgb_hex((300, -4, 0)) == "#ff0000"

    def test_none(self):
        assert _rgb_hex(None) is None


class TestPaletteColors:
    def test_colour_palette_without_dimmer_is_full_colour(self):
        # Par: R=ch2 G=ch3 B=ch4 (address 0, offsets 1-3 → channels 2-4)
        assert _palette_colors({"2": 255, "3": 0, "4": 128}, [RGB_PAR], info) == ["#ff0080"]

    def test_one_entry_per_covered_fixture_in_order(self):
        values = {"2": 255, "3": 0, "4": 0, "9": 0, "10": 0, "11": 255}
        assert _palette_colors(values, [RGB_PAR, RGB_PAR_2, WWA], info) == ["#ff0000", "#0000ff"]

    def test_intensity_palette_is_grey_at_its_level(self):
        assert _palette_colors({"1": 128}, [RGB_PAR], info) == ["#808080"]

    def test_dimmer_scales_the_colour(self):
        assert _palette_colors({"1": 0, "2": 255, "3": 255, "4": 255}, [RGB_PAR], info) == ["#000000"]

    def test_fixture_without_colour_roles_is_none(self):
        assert _palette_colors({"21": 0, "22": 0}, [WWA], info) == [None]

    def test_bad_values_ignored(self):
        assert _palette_colors({"x": 1, "2": "nope"}, [RGB_PAR], info) == []

    def test_empty(self):
        assert _palette_colors({}, [RGB_PAR], info) == []


def _scene(text_by_fixture):
    root = ET.Element("Function", {"ID": "5", "Type": "Scene", "Name": "S"})
    for fid, text in text_by_fixture.items():
        fv = ET.SubElement(root, "FixtureVal", {"ID": str(fid)})
        fv.text = text
    return root


class TestSceneColors:
    def test_one_colour_per_fixture(self, monkeypatch):
        monkeypatch.setattr("app._fixture_channels_info", info)
        root = _scene({0: "0,255,1,255,2,0,3,0", 1: "0,255,1,0,2,0,3,255"})
        assert _scene_colors(root, fixtures=[RGB_PAR, RGB_PAR_2]) == ["#ff0000", "#0000ff"]

    def test_empty_scene(self, monkeypatch):
        monkeypatch.setattr("app._fixture_channels_info", info)
        assert _scene_colors(_scene({}), fixtures=[RGB_PAR]) == []


class TestDominantColor:
    def test_most_common_wins(self):
        assert _dominant_color(["#ff0000", "#0000ff", "#0000ff", None]) == "#0000ff"

    def test_tie_goes_to_first_seen(self):
        assert _dominant_color(["#ff0000", "#0000ff"]) == "#ff0000"

    def test_dark_and_missing_are_ignored(self):
        assert _dominant_color(["#000000", "#000000", "#00ff00"]) == "#00ff00"

    def test_all_dark_is_none(self):
        assert _dominant_color(["#000000", None]) is None
        assert _dominant_color([]) is None


class TestChaseStepColors:
    def test_one_per_step_in_step_order(self, monkeypatch):
        monkeypatch.setattr("app._fixture_channels_info", info)
        red = _scene({0: "0,255,1,255,2,0,3,0", 1: "0,255,1,255,2,0,3,0"})
        blue = _scene({0: "0,255,1,0,2,0,3,255"})
        chase = ET.Element("Function", {"ID": "9", "Type": "Chaser"})
        ET.SubElement(chase, "Step", {"Number": "1", "Values": "11"})
        ET.SubElement(chase, "Step", {"Number": "0", "Values": "10"})
        ET.SubElement(chase, "Step", {"Number": "2", "Values": "99"})   # scene gone
        colors = _chase_step_colors(chase, {10: red, 11: blue}, 12345.0, [RGB_PAR, RGB_PAR_2])
        assert colors == ["#ff0000", "#0000ff", None]
