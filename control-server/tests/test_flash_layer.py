"""flash_layer.py: holds over the look, HTP and LTP, release back to what's underneath."""
import flash_layer as fl


def _layer(**under):
    layer = fl.FlashLayer()
    layer.filter_pairs([(int(k[1:]), v) for k, v in under.items()])
    return layer


def test_parse_channel_command():
    assert fl.parse_channel_command("CH|12|255") == (12, 255)
    assert fl.parse_channel_command("CH|3|300") == (3, 255)
    assert fl.parse_channel_command("CH|0|10") is None
    assert fl.parse_channel_command("CH|x|10") is None
    assert fl.parse_channel_command("GM_VALUE|10") is None
    assert fl.parse_channel_command(None) is None


def test_writes_pass_through_when_nothing_is_held():
    layer = fl.FlashLayer()
    assert layer.filter_commands(["CH|1|80", "GM_VALUE|200"]) == ["CH|1|80", "GM_VALUE|200"]
    assert layer.under(1) == 80 and layer.known(1) and not layer.known(2)
    assert not layer.active


def test_htp_flash_raises_and_release_restores():
    layer = _layer(c1=80, c2=200)
    hold, frame = layer.press({1: 255, 2: 150})
    assert frame == {1: 255, 2: 200}            # HTP: never dims channel 2
    assert layer.active
    assert layer.release(hold) == {1: 80, 2: 200}
    assert not layer.active


def test_writes_while_held_change_what_release_goes_back_to():
    layer = _layer(c1=80)
    hold, _ = layer.press({1: 255})
    # An effect or a scene writes channel 1 under the flash: the flash wins…
    assert layer.filter_commands(["CH|1|30"]) == ["CH|1|255"]
    assert layer.filter_pairs([(1, 40)]) == [(1, 255)]
    # …and the release lands on the newest level.
    assert layer.release(hold) == {1: 40}


def test_htp_write_above_the_flash_shows():
    layer = _layer(c1=0)
    layer.press({1: 128})
    assert layer.filter_commands(["CH|1|200"]) == ["CH|1|200"]


def test_ltp_replaces_and_latest_wins():
    layer = _layer(c2=255, c3=0)
    red, frame = layer.press({2: 255, 3: 0}, ltp=[2, 3])
    assert frame == {2: 255, 3: 0}
    blue, frame = layer.press({2: 0, 3: 255}, ltp=[2, 3])
    assert frame == {2: 0, 3: 255}
    assert layer.release(blue) == {2: 255, 3: 0}  # back to the red hold
    assert layer.release(red) == {2: 255, 3: 0}   # and to the look


def test_htp_goes_on_top_of_ltp():
    layer = _layer(c1=100)
    layer.press({1: 0}, ltp=[1])                 # a solo holds channel 1 dark
    assert layer.effective(1) == 0
    layer.press({1: 200})                        # another flash on it still shows
    assert layer.effective(1) == 200


def test_seed_from_current_for_unwritten_channels():
    layer = fl.FlashLayer()
    hold, frame = layer.press({5: 255}, current={5: 90})
    assert frame == {5: 255}
    assert layer.release(hold) == {5: 90}


def test_unknown_channel_without_current_goes_back_to_zero():
    layer = fl.FlashLayer()
    hold, _ = layer.press({5: 255})
    assert layer.release(hold) == {5: 0}


def test_same_owner_and_key_replaces():
    layer = _layer(c1=10, c2=20)
    first, _ = layer.press({1: 255}, owner="osc", key="group:front")
    second, frame = layer.press({2: 255}, owner="osc", key="group:front")
    assert first != second
    assert frame == {1: 10, 2: 255}               # channel 1 let go, channel 2 held
    assert [h["id"] for h in layer.holds()] == [second]


def test_release_where_owner_and_key():
    layer = _layer(c1=10, c2=20, c3=30)
    layer.press({1: 255}, owner="sid-a", key="front")
    layer.press({2: 255}, owner="sid-a", key="back")
    layer.press({3: 255}, owner="sid-b", key="front")
    assert layer.release_where(owner="sid-a", key="front") == {1: 10}
    assert layer.release_where(owner="sid-a") == {2: 20}
    assert len(layer.holds()) == 1
    assert layer.release_all() == {3: 30}


def test_overlapping_holds_release_to_the_other():
    layer = _layer(c1=50)
    a, _ = layer.press({1: 255})
    b, _ = layer.press({1: 180})
    assert layer.release(a) == {1: 180}
    assert layer.release(b) == {1: 50}


def test_release_unknown_or_bad_id():
    layer = _layer(c1=50)
    assert layer.release(999) == {}
    assert layer.release("nope") == {}


def test_drop_all_restores_nothing():
    layer = _layer(c1=50)
    layer.press({1: 255})
    assert layer.drop_all() == 1
    assert not layer.active
    assert layer.filter_commands(["CH|1|0"]) == ["CH|1|0"]


def test_bad_levels_are_skipped():
    layer = fl.FlashLayer()
    hold, frame = layer.press({"x": 255, 0: 255, 4: "loud", 6: 999})
    assert frame == {6: 255}
    assert layer.filter_pairs([("x", 1), (2, None), (3, 7)]) == [(3, 7)]


def test_hold_count_is_bounded():
    layer = fl.FlashLayer()
    for i in range(fl.MAX_HOLDS + 5):
        layer.press({1: 255}, key=f"k{i}")
    assert len(layer.holds()) == fl.MAX_HOLDS
