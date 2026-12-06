"""The Console's browser colour maths (static/js/console_view.js liveRgb)
and the server's (_fixture_values_to_rgb) must agree. Both are checked
against tests/fixtures/live_colour_cases.json; this is the Python half."""
import json
from pathlib import Path

import pytest
from app import _fixture_values_to_rgb

CASES = json.loads((Path(__file__).parent / "fixtures" / "live_colour_cases.json").read_text())["cases"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_server_colour_matches_shared_case(case):
    channels = [{"role": k, "value": v, "offset": i} for i, (k, v) in enumerate(case["roles"].items())]
    rgb = _fixture_values_to_rgb(channels)
    assert (list(rgb) if rgb else None) == case["rgb"]


def test_uv_adds_violet():
    assert _fixture_values_to_rgb([{"role": "uv", "value": 255, "offset": 0}]) == (110, 0, 200)
    assert _fixture_values_to_rgb([
        {"role": "dimmer", "value": 0, "offset": 0}, {"role": "uv", "value": 255, "offset": 1},
    ]) == (0, 0, 0)
