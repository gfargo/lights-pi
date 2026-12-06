"""effects.swatch_colors: the colours an effect's swatch picker shows."""
import effects


def test_two_color_pair_normalised():
    assert effects.swatch_colors({"type": "two_color", "colors": ["#F30", "#0040ff"]}) == ["#ff3300", "#0040ff"]


def test_color_cycle_hex_in_order():
    fx = {"type": "color_cycle", "colors": ["#0030ff", "#00a0a0", "#00ff40"], "palettes": []}
    assert effects.swatch_colors(fx) == ["#0030ff", "#00a0a0", "#00ff40"]


def test_color_cycle_palettes_use_lookup():
    fx = {"type": "color_cycle", "colors": [], "palettes": ["1", "2", "9"]}
    lookup = {"1": "#0000ff", "2": "#00ff00"}
    assert effects.swatch_colors(fx, lookup.get) == ["#0000ff", "#00ff00", None]


def test_color_cycle_palettes_without_lookup_are_unknown():
    assert effects.swatch_colors({"type": "color_cycle", "palettes": ["1", "2"]}) == [None, None]


def test_rainbow_sweeps_hues():
    assert effects.swatch_colors({"type": "rainbow"}) == effects.RAINBOW_SWATCH


def test_dimmer_effects_have_no_colour():
    assert effects.swatch_colors({"type": "dimmer_wave"}) == []
    assert effects.swatch_colors({"type": "dimmer_pulse", "colors": []}) == []
