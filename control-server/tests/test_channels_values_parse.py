"""getChannelsValues replies from QLC+ 4.14.1 and 4.14.2+.

4.14.1 sends <ch>|<value>|<type> per channel; later versions append an
override flag, <ch>|<value>|<type>|<override>. Reading the new layout three
fields at a time scrambles every channel (seen on the Pi with 4.14.4), so the
parser works out the layout from the reply itself.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mock_dmx  # noqa: E402
from app import _parse_channels_values  # noqa: E402

# QLC+ joins the groups with "|" and strips the final separator.
OLD = "QLC+API|getChannelsValues|1|50||2|255|#FF0000|3|0||4|2|"
NEW = "QLC+API|getChannelsValues|1|50||0|2|255|#FF0000|1|3|0||0|4|2||0"
EXPECTED = {1: 50, 2: 255, 3: 0, 4: 2}


def test_old_layout():
    assert _parse_channels_values(OLD) == EXPECTED


def test_new_layout_with_override_flag():
    assert _parse_channels_values(NEW) == EXPECTED


@pytest.mark.parametrize("value", [2, 3])
def test_values_that_look_like_channel_numbers(value):
    # A value equal to the next channel number must not change the layout.
    old = f"QLC+API|getChannelsValues|1|{value}||2|{value}||3|{value}|"
    new = f"QLC+API|getChannelsValues|1|{value}||0|2|{value}||0|3|{value}||0"
    want = {1: value, 2: value, 3: value}
    assert _parse_channels_values(old) == want
    assert _parse_channels_values(new) == want


def test_single_channel_both_layouts():
    assert _parse_channels_values("QLC+API|getChannelsValues|1|128|") == {1: 128}
    assert _parse_channels_values("QLC+API|getChannelsValues|1|128||0") == {1: 128}


def test_offset_start_and_second_universe():
    new = "QLC+API|getChannelsValues|513|10||0|514|20||1"
    assert _parse_channels_values(new) == {513: 10, 514: 20}


@pytest.mark.parametrize("msg", ["", "QLC+API|getChannelsValues|", "QLC+API|getChannelsValues", None])
def test_empty_replies(msg):
    assert _parse_channels_values(msg) == {}


def test_mock_reply_round_trips():
    mock_dmx.apply_commands(["CH|1|200", "CH|2|100"])
    parsed = _parse_channels_values(mock_dmx.serialize_get_channels_values(4))
    assert parsed == {1: 200, 2: 100, 3: 0, 4: 0}
