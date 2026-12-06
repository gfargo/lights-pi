"""grand_master.py: level parsing, QLC+ command and push parsing."""
import grand_master as gm
import pytest


def test_level_from_value_or_percent():
    assert gm.level_from_body({"value": 128}) == (128, None)
    assert gm.level_from_body({"value": 300}) == (255, None)
    assert gm.level_from_body({"value": -4}) == (0, None)
    assert gm.level_from_body({"percent": 50}) == (128, None)
    assert gm.level_from_body({"percent": 100}) == (255, None)
    assert gm.level_from_body({"percent": 140}) == (255, None)
    assert gm.level_from_body({"percent": 0}) == (0, None)


@pytest.mark.parametrize("body", [None, [], {}, {"value": "loud"}, {"value": True},
                                  {"percent": "nan"}, {"value": None, "percent": None}])
def test_level_from_body_rejects(body):
    level, err = gm.level_from_body(body)
    assert level is None and err


def test_percent_and_command():
    assert gm.percent(255) == 100 and gm.percent(0) == 0 and gm.percent(128) == 50
    assert gm.command(77) == "GM_VALUE|77"
    assert gm.command(999) == "GM_VALUE|255"


def test_parse_push():
    assert gm.parse_push("GM_VALUE|200|78%") == 200
    assert gm.parse_push("GM_VALUE|12") == 12
    assert gm.parse_push("GM_VALUE|x|y") is None
    assert gm.parse_push("QLC+API|getChannelsValues|1|0") is None
    assert gm.parse_push(b"GM_VALUE|1") is None


def test_stored_level():
    assert gm.stored_level({"value": 40}) == 40
    assert gm.stored_level({}) == 255
    assert gm.stored_level({"value": "x"}) == 255
    assert gm.stored_level(["nope"]) == 255


PRO_H = [{"offset": 0, "role": "dimmer"}, {"offset": 1, "role": "red"}, {"offset": 2, "role": "green"},
         {"offset": 3, "role": "blue"}, {"offset": 4, "role": "amber"}, {"offset": 5, "role": "macro"},
         {"offset": 6, "role": "strobe"}]
PAR_56 = [{"offset": 0, "role": "red"}, {"offset": 1, "role": "green"}, {"offset": 2, "role": "blue"}]


def test_even_ltp_offsets_only_on_fixtures_with_a_dimmer():
    assert gm.even_ltp_offsets(PRO_H) == [1, 2, 3, 4]
    assert gm.even_ltp_offsets(PAR_56) == []
    assert gm.even_ltp_offsets([{"offset": 0, "role": "dimmer"}]) == []
    assert gm.even_ltp_offsets(None) == []


def test_merged_forced_ltp_adds_and_keeps_existing():
    assert gm.merged_forced_ltp(None, [1, 2, 3]) == "1,2,3"
    assert gm.merged_forced_ltp("6", [3, 1]) == "1,3,6"
    assert gm.merged_forced_ltp("3,1", [1, 3]) is None
    assert gm.merged_forced_ltp("", []) is None
    assert gm.merged_forced_ltp(" 2 , x", [2]) is None
