"""Simple Desk overrides (#447).

Every level the server writes is a Simple Desk override in QLC+, which wins
over QLC+'s own functions until sdResetChannel lets go of it. These cover
the pure parts: reading the override flags, choosing the channels to reset
for a chase QLC+ runs, and the channel test's release. What a reset does to
the output was measured in a real QLC+ 4.14.4 (docs/QLC_WEBSOCKET_API.md).
"""
import asyncio
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app  # noqa: E402
from app import (  # noqa: E402
    _handover_channels,
    _parse_channel_flags,
    _qlc_owns_channel,
    _reset_channel_commands,
)

# A real QLC+ 4.14.4 reply: scene A running (dimmer 1 at 200, red 2 at 255,
# strobe 8, red 13), with channels 3, 8 and 16 written by CH (overrides).
# Channel 16 has no fixture.
REPLY = ("QLC+API|getChannelsValues|1|200|0.#000000|0|2|255|0.#FF0000|0|3|40|0.#00FF00|1|4|0|0.#0000FF|0"
         "|5|0|0.#FF7E00|0|6|0|0.#FFFFFF|0|7|0|0.#9400D3|0|8|10|6|1|9|0|1|0|10|0|10|0|11|0|9|0|12|0|3|0"
         "|13|100|0.#FF0000|0|14|0|0.#00FF00|0|15|0|0.#0000FF|0|16|5||1")


# --- reading the flags ---------------------------------------------------------

def test_flags_from_a_real_reply():
    flags = _parse_channel_flags(REPLY)
    assert len(flags) == 16
    assert flags[1] == ("0.#000000", False)
    assert flags[3] == ("0.#00FF00", True)
    assert flags[8] == ("6", True)
    assert flags[16] == ("", True)
    assert sorted(ch for ch, (_kind, overridden) in flags.items() if overridden) == [3, 8, 16]


def test_flags_agree_with_the_levels_parser():
    assert set(_parse_channel_flags(REPLY)) == set(app._parse_channels_values(REPLY))


def test_qlc_4_14_1_reply_has_no_flags():
    # Three fields a channel: nothing is known to be overridden, so nothing
    # is ever reset on its account.
    assert _parse_channel_flags("QLC+API|getChannelsValues|1|50||2|255|#FF0000|3|0||4|2|") == {}


@pytest.mark.parametrize("msg", ["", None, "QLC+API|getChannelsValues", "QLC+API|getChannelsValues|OK"])
def test_flags_of_an_empty_or_odd_reply(msg):
    assert _parse_channel_flags(msg) == {}


def test_single_channel_reply():
    assert _parse_channel_flags("QLC+API|getChannelsValues|4|200|0.#000000|1") == {4: ("0.#000000", True)}


def test_fetch_passes_flags_only_to_the_task_that_asked(monkeypatch):
    async def reply(_command, response_marker=None, timeout=2.0):
        return REPLY
    monkeypatch.setattr(app, "_qlc_request_reply", reply)

    async def both():
        values, flags = await app._fetch_channel_flags(16)
        plain = await app._fetch_channel_values(16)
        return values, flags, plain, app._channel_flags_sink.get()

    values, flags, plain, sink_after = asyncio.run(both())
    assert values == plain and values[3] == 40
    assert flags[3] == ("0.#00FF00", True)
    assert sink_after is None


def test_fetch_gives_no_flags_when_the_read_failed(monkeypatch):
    async def reply(_command, response_marker=None, timeout=2.0):
        raise TimeoutError
    monkeypatch.setattr(app, "_qlc_request_reply", reply)
    assert asyncio.run(app._fetch_channel_flags(16)) == ({}, {})


# --- choosing what to reset for a chase ---------------------------------------

FLAGS = _parse_channel_flags(REPLY)


def test_only_overridden_channels_the_chase_uses_are_reset():
    # The chase uses 1, 2, 3 and 8; of those QLC+ reports 3 and 8 overridden.
    assert _handover_channels({1, 2, 3, 8}, FLAGS, set()) == [3, 8]


def test_an_override_outside_the_chase_is_left_alone():
    # 16 is overridden (the server's look) but the chase doesn't use it.
    assert 16 not in _handover_channels({1, 2, 3, 8}, FLAGS, set())


def test_a_channel_never_overridden_is_not_reset():
    # A reset would zero a level a stopped scene left on it.
    assert _handover_channels({1, 2, 13}, FLAGS, set()) == []


def test_channels_the_server_is_driving_are_left_alone():
    assert _handover_channels({3, 8}, FLAGS, {8}) == [3]
    assert _handover_channels({3, 8}, FLAGS, {3, 8}) == []


def test_no_flags_means_no_resets():
    assert _handover_channels({1, 2, 3}, {}, set()) == []


def test_channels_missing_from_the_reply_are_not_reset():
    # A read cut short (a universe QLC+ doesn't have) says nothing about them.
    assert _handover_channels({3, 600}, FLAGS, set()) == [3]


def test_reset_commands_use_the_absolute_channel():
    assert _reset_channel_commands([3, 520]) == ["QLC+API|sdResetChannel|3", "QLC+API|sdResetChannel|520"]
    assert _reset_channel_commands([]) == []


# --- the channels a chase uses -------------------------------------------------

def _workspace(monkeypatch):
    engine = ET.fromstring(
        '<Engine>'
        '<Function ID="1" Type="Scene" Name="A"><FixtureVal ID="0">0,200,1,255</FixtureVal></Function>'
        '<Function ID="2" Type="Scene" Name="B"><FixtureVal ID="0">0,30,2,255</FixtureVal>'
        '<FixtureVal ID="1">1,120</FixtureVal></Function>'
        '<Function ID="4" Type="Chaser" Name="snap">'
        '<Step Number="1">2</Step><Step Number="0">1</Step><Step Number="2">77</Step></Function>'
        '</Engine>')
    scenes = {f.get("ID"): f for f in engine if f.get("Type") == "Scene"}
    monkeypatch.setattr(app, "_find_scene_element", lambda ref: scenes.get(str(ref)))
    monkeypatch.setattr(app, "get_workspace_fixtures", lambda: [
        {"id": 0, "universe": 0, "address": 0, "channels": 7},
        {"id": 1, "universe": 1, "address": 12, "channels": 3},
    ])
    return next(f for f in engine if f.get("Type") == "Chaser")


def test_chase_channels_are_the_union_of_its_steps(monkeypatch):
    chase = _workspace(monkeypatch)
    # Fixture 0 at address 0: offsets 0, 1, 2 are channels 1, 2, 3. Fixture 1
    # in the second universe at address 12: offset 1 is channel 512 + 14.
    # Step 77 is not a scene in this workspace and adds nothing.
    assert app._chase_channels(chase) == {1, 2, 3, 526}


# --- the hand-over itself: what is sent, and in which order --------------------

def _fake_qlc(monkeypatch, status="Running", reply=REPLY):
    sent = []

    async def request(command, response_marker=None, timeout=2.0):
        sent.append(command)
        if "getFunctionStatus" in command:
            return f"QLC+API|getFunctionStatus|{status}"
        return reply
    monkeypatch.setattr(app, "_qlc_request_reply", request)
    return sent


def test_hand_over_reads_then_checks_the_function_then_resets(monkeypatch):
    sent = _fake_qlc(monkeypatch)
    released = asyncio.run(app._hand_over_to_function_async(4, {1, 2, 3, 8}, set()))
    assert released == [3, 8]
    assert sent == [
        "QLC+API|getChannelsValues|1|1|8",
        "QLC+API|getFunctionStatus|4",
        "QLC+API|sdResetChannel|3",
        "QLC+API|sdResetChannel|8",
    ]


@pytest.mark.parametrize("status", ["Stopped", "Undefined", ""])
def test_nothing_is_reset_unless_qlc_reports_the_chase_running(monkeypatch, status):
    # With no function on them, reset channels drop to 0: the look would go dark.
    sent = _fake_qlc(monkeypatch, status=status)
    assert asyncio.run(app._hand_over_to_function_async(4, {1, 2, 3, 8}, set())) == []
    assert not [c for c in sent if "sdReset" in c]


def test_nothing_is_asked_about_the_chase_when_nothing_is_overridden(monkeypatch):
    sent = _fake_qlc(monkeypatch)
    assert asyncio.run(app._hand_over_to_function_async(4, {1, 2, 13}, set())) == []
    assert sent == ["QLC+API|getChannelsValues|1|1|13"]


def test_a_held_flash_keeps_its_channel(monkeypatch):
    sent = _fake_qlc(monkeypatch)
    monkeypatch.setattr(app._flash, "held_channels", lambda: {3})
    assert asyncio.run(app._hand_over_to_function_async(4, {3, 8}, set())) == [8]
    assert "QLC+API|sdResetChannel|3" not in sent


def test_a_failed_read_resets_nothing(monkeypatch):
    sent = _fake_qlc(monkeypatch, reply="QLC+API|getChannelsValues|1|0||0")     # answers some other read
    assert asyncio.run(app._hand_over_to_function_async(4, {1, 2, 3, 8}, set())) == []
    assert not [c for c in sent if "sdReset" in c]


def test_mock_mode_hands_nothing_over(monkeypatch):
    monkeypatch.setattr(app, "MOCK_DMX", True)
    monkeypatch.setattr(app, "_qlc_run", lambda *a, **k: pytest.fail("no QLC+ call in mock mode"))
    assert app._hand_over_to_chase(ET.fromstring('<Function ID="4" Type="Chaser"/>'), 4) == []


def test_hand_over_never_raises(monkeypatch):
    chase = _workspace(monkeypatch)
    monkeypatch.setattr(app, "MOCK_DMX", False)

    def boom(coro, timeout=10):
        coro.close()
        raise TimeoutError
    monkeypatch.setattr(app, "_qlc_run", boom)
    assert app._hand_over_to_chase(chase, 4) == []


# --- the server's own writers ---------------------------------------------------

def test_server_driven_channels(monkeypatch):
    monkeypatch.setattr(app, "_fx_base", {5: 10, 6: 20})
    monkeypatch.setattr(app, "_audio_react", {"base": {9: 0}})
    monkeypatch.setattr(app, "_look_state", {"run": 1, "fading": True, "target": {20, 21}, "overridden": {21}})
    monkeypatch.setattr(app, "_tap_runners", {})
    monkeypatch.setattr(app, "_channel_test", {"channel": 30, "previous": 0, "value": 9, "timer": None})
    assert app._server_driven_channels() == {5, 6, 9, 20, 30}


def test_a_finished_look_fade_drives_nothing(monkeypatch):
    monkeypatch.setattr(app, "_fx_base", {})
    monkeypatch.setattr(app, "_audio_react", None)
    monkeypatch.setattr(app, "_look_state", {"run": 1, "fading": False, "target": {20}, "overridden": set()})
    monkeypatch.setattr(app, "_tap_runners", {})
    monkeypatch.setattr(app, "_channel_test", None)
    assert app._server_driven_channels() == set()


# --- the channel test's release -------------------------------------------------

def test_an_intensity_channel_that_is_not_overridden_is_qlcs_own():
    assert _qlc_owns_channel(("0.#000000", False))
    assert _qlc_owns_channel(("0.#FF0000", False))


def test_an_overridden_channel_is_written_back():
    assert not _qlc_owns_channel(("0.#000000", True))


@pytest.mark.parametrize("kind", ["6", "1", "10", ""])
def test_other_channels_are_written_back(kind):
    # A reset moves a non-intensity channel to its default (measured), which
    # isn't always the level it had; an unpatched channel has no type at all.
    assert not _qlc_owns_channel((kind, False))


def test_unknown_flags_are_written_back():
    assert not _qlc_owns_channel(None)


@pytest.fixture
def channel_test(monkeypatch):
    """A test held on channel 4, with what the release sends recorded."""
    calls = []
    monkeypatch.setattr(app, "_channel_test_level", lambda ch: 255)       # still at the test level
    monkeypatch.setattr(app, "_channel_test_send", lambda ch, v: calls.append(("write", ch, v)) or True)
    monkeypatch.setattr(app, "_channel_test_reset", lambda ch: calls.append(("reset", ch)) or True)

    def hold(qlc_owned):
        monkeypatch.setattr(app, "_channel_test",
                            {"channel": 4, "previous": 200, "value": 255, "timer": None, "qlc_owned": qlc_owned})
    return hold, calls


def test_release_resets_a_channel_that_was_qlcs_own(channel_test):
    hold, calls = channel_test
    hold(True)
    assert app._channel_test_release() is True
    assert calls == [("reset", 4)]
    assert app._channel_test is None


def test_release_writes_back_a_level_the_server_held(channel_test):
    hold, calls = channel_test
    hold(False)
    assert app._channel_test_release() is True
    assert calls == [("write", 4, 200)]


def test_release_leaves_a_channel_something_else_has_set(channel_test, monkeypatch):
    hold, calls = channel_test
    hold(True)
    monkeypatch.setattr(app, "_channel_test_level", lambda ch: 90)        # a scene set it since
    assert app._channel_test_release() is True
    assert calls == []


def test_a_failed_reset_keeps_the_hold(channel_test, monkeypatch):
    hold, calls = channel_test
    hold(True)
    monkeypatch.setattr(app, "_channel_test_reset", lambda ch: False)
    armed = []
    monkeypatch.setattr(app, "_channel_test_arm", lambda h: armed.append(h["channel"]))
    assert app._channel_test_release() is False
    assert armed == [4] and app._channel_test is not None


def test_a_hold_from_before_this_change_is_written_back(channel_test, monkeypatch):
    _hold, calls = channel_test
    monkeypatch.setattr(app, "_channel_test", {"channel": 4, "previous": 200, "value": 255, "timer": None})
    assert app._channel_test_release() is True
    assert calls == [("write", 4, 200)]


def test_a_channel_under_a_held_flash_is_written_back(monkeypatch):
    _fake_qlc(monkeypatch)
    monkeypatch.setattr(app._flash, "held_channels", lambda: {1})
    assert asyncio.run(app._channel_test_qlc_owned_async(1)) is False


def test_ownership_read_from_qlc(monkeypatch):
    _fake_qlc(monkeypatch)
    monkeypatch.setattr(app._flash, "held_channels", lambda: set())
    assert asyncio.run(app._channel_test_qlc_owned_async(1)) is True       # scene A's dimmer
    assert asyncio.run(app._channel_test_qlc_owned_async(3)) is False      # an override
    assert asyncio.run(app._channel_test_qlc_owned_async(8)) is False      # not intensity


def test_ownership_is_never_claimed_when_qlc_cannot_say(monkeypatch):
    monkeypatch.setattr(app, "MOCK_DMX", False)

    def boom(coro, timeout=10):
        coro.close()
        raise TimeoutError
    monkeypatch.setattr(app, "_qlc_run", boom)
    assert app._channel_test_qlc_owned(4) is False
    monkeypatch.setattr(app, "MOCK_DMX", True)
    monkeypatch.setattr(app, "_qlc_run", lambda *a, **k: pytest.fail("no QLC+ call in mock mode"))
    assert app._channel_test_qlc_owned(4) is False
