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
    monkeypatch.setattr(app, "HANDOVER_RUNNING_WAIT_S", 0.05)
    monkeypatch.setattr(app, "HANDOVER_RUNNING_POLL_S", 0.01)
    sent = _fake_qlc(monkeypatch, status=status)
    assert asyncio.run(app._hand_over_to_function_async(4, {1, 2, 3, 8}, set())) is None
    assert not [c for c in sent if "sdReset" in c]


def test_a_chase_qlc_still_calls_stopped_is_asked_again(monkeypatch):
    # QLC+ says Stopped for about 50 ms after a start (measured): one answer
    # is not enough to give up on.
    monkeypatch.setattr(app, "HANDOVER_RUNNING_POLL_S", 0.001)
    answers = iter(["Stopped", "Stopped", "Running"])
    sent = []

    async def request(command, response_marker=None, timeout=2.0):
        sent.append(command)
        if "getFunctionStatus" in command:
            return f"QLC+API|getFunctionStatus|{next(answers)}"
        return REPLY
    monkeypatch.setattr(app, "_qlc_request_reply", request)
    assert asyncio.run(app._hand_over_to_function_async(4, {1, 2, 3, 8}, set())) == [3, 8]
    assert sent.count("QLC+API|getFunctionStatus|4") == 3
    assert sent[-2:] == ["QLC+API|sdResetChannel|3", "QLC+API|sdResetChannel|8"]


def test_a_function_qlc_does_not_have_is_not_asked_about_again(monkeypatch):
    sent = _fake_qlc(monkeypatch, status="Undefined")
    assert asyncio.run(app._function_running_async(99)) is False
    assert sent == ["QLC+API|getFunctionStatus|99"]


def test_the_wait_for_running_is_bounded(monkeypatch):
    monkeypatch.setattr(app, "HANDOVER_RUNNING_WAIT_S", 0.05)
    monkeypatch.setattr(app, "HANDOVER_RUNNING_POLL_S", 0.01)
    sent = _fake_qlc(monkeypatch, status="Stopped")
    assert asyncio.run(app._function_running_async(4)) is False
    assert 2 <= len(sent) <= 8


def test_a_blackout_since_the_start_stops_the_hand_over(monkeypatch):
    sent = _fake_qlc(monkeypatch)
    monkeypatch.setattr(app, "_fade_gen", 7)
    assert asyncio.run(app._hand_over_to_function_async(4, {1, 2, 3, 8}, set(), blackouts=6)) is None
    assert not [c for c in sent if "sdReset" in c]
    assert asyncio.run(app._hand_over_to_function_async(4, {1, 2, 3, 8}, set(), blackouts=7)) == [3, 8]


def test_nothing_is_asked_about_the_chase_when_nothing_is_overridden(monkeypatch):
    sent = _fake_qlc(monkeypatch)
    assert asyncio.run(app._hand_over_to_function_async(4, {1, 2, 13}, set())) == []
    assert sent == ["QLC+API|getChannelsValues|1|1|13"]


def test_when_everything_pinned_is_being_driven_nothing_is_reset(monkeypatch):
    sent = _fake_qlc(monkeypatch)
    assert asyncio.run(app._hand_over_to_function_async(4, {3, 8}, {3, 8})) == []
    assert not [c for c in sent if "sdReset" in c]


def test_a_held_flash_keeps_its_channel(monkeypatch):
    sent = _fake_qlc(monkeypatch)
    monkeypatch.setattr(app._flash, "held_channels", lambda: {3})
    assert asyncio.run(app._hand_over_to_function_async(4, {3, 8}, set())) == [8]
    assert "QLC+API|sdResetChannel|3" not in sent


def test_a_failed_read_resets_nothing(monkeypatch):
    sent = _fake_qlc(monkeypatch, reply="QLC+API|getChannelsValues|1|0||0")     # answers some other read
    assert asyncio.run(app._hand_over_to_function_async(4, {1, 2, 3, 8}, set())) is None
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

def _quiet_server(monkeypatch, **state):
    """Nothing in the server writing, except what *state* says."""
    quiet = {
        "_fx_base": {}, "_audio_react": None, "_tap_runners": {}, "_channel_test": None,
        "_look_state": {"run": 1, "fading": False, "overridden": set()},
        "_bright_fade": {"overridden": set(), "fading": False},
        "_flash_strobe": {"gen": 0, "hz": 0.0, "levels": {}},
    }
    for name, value in {**quiet, **state}.items():
        monkeypatch.setattr(app, name, value)
    monkeypatch.setitem(app._stack_rt, "fade", None)
    monkeypatch.setitem(app._stack_rt, "overridden", set())


def test_nothing_running_drives_nothing(monkeypatch):
    _quiet_server(monkeypatch)
    assert app._server_driven_channels() == set()


def test_server_driven_channels(monkeypatch):
    _quiet_server(
        monkeypatch,
        _fx_base={5: 10, 6: 20},
        _audio_react={"base": {9: 0}},
        _look_state={"run": 1, "fading": True, "target": {20, 21}, "overridden": {21}},
        _channel_test={"channel": 30, "previous": 0, "value": 9, "timer": None})
    assert app._server_driven_channels() == {5, 6, 9, 20, 30}


def test_a_finished_look_fade_drives_nothing(monkeypatch):
    _quiet_server(monkeypatch, _look_state={"run": 1, "fading": False, "target": {20}, "overridden": set()})
    assert app._server_driven_channels() == set()


def test_a_cue_stack_fade_drives_its_channels(monkeypatch):
    _quiet_server(monkeypatch)
    monkeypatch.setitem(app._stack_rt, "fade", {"cue_id": 1, "waiting": False, "channels": frozenset({1, 2, 3})})
    monkeypatch.setitem(app._stack_rt, "overridden", {2})      # a fader took 2 away from the fade
    assert app._server_driven_channels() == {1, 3}


def test_a_cue_stack_fade_waiting_out_its_delay_counts(monkeypatch):
    _quiet_server(monkeypatch)
    monkeypatch.setitem(app._stack_rt, "fade", {"cue_id": 1, "waiting": True, "channels": frozenset({4})})
    assert app._server_driven_channels() == {4}


def test_the_cue_stack_fade_task_says_which_channels_it_fades(monkeypatch):
    seen = []

    async def levels(_max_ch):
        seen.append(dict(app._stack_rt["fade"]))       # still waiting: the delay has passed
        return {}

    async def send(_commands):
        seen.append(dict(app._stack_rt["fade"]))
    monkeypatch.setattr(app, "_fetch_channel_values", levels)
    monkeypatch.setattr(app, "_qlc_send_commands", send)
    monkeypatch.setattr(app, "_call_on_hub", lambda *a, **k: None)
    monkeypatch.setattr(app, "_emit", lambda *a, **k: None)
    monkeypatch.setitem(app._stack_rt, "fade", None)
    monkeypatch.setitem(app._stack_rt, "levels", {})
    monkeypatch.setitem(app._stack_rt, "overridden", set())
    cue = {"id": 1, "delay_ms": 1, "fade_ms": 0, "fade_out_ms": None, "follow_ms": None}
    asyncio.run(app._run_cue_stack_fade_async(app._stack_rt["run"], cue, {7: 255, 8: 10}))
    assert seen and all(fade["channels"] == {7, 8} for fade in seen)
    assert seen[0]["waiting"] is True


def test_a_brightness_fade_drives_its_channels(monkeypatch):
    _quiet_server(monkeypatch, _bright_fade={"overridden": {11}, "fading": True, "channels": frozenset({10, 11})})
    assert app._server_driven_channels() == {10}
    _quiet_server(monkeypatch, _bright_fade={"overridden": set(), "fading": False, "channels": frozenset({10})})
    assert app._server_driven_channels() == set()


def test_starting_a_brightness_fade_records_its_channels(monkeypatch):
    fixture = {"id": 0, "universe": 0, "address": 0, "channels": 7}
    monkeypatch.setattr(app, "_target_fixtures", lambda groups: [fixture])
    monkeypatch.setattr(app, "_fixture_roles", lambda f: {"brightness": [0, 3]})
    monkeypatch.setattr(app, "get_current_channel_values", lambda max_ch=None: {1: 200, 4: 100})

    def submit(coro):
        coro.close()
    monkeypatch.setattr(app, "_qlc_submit", submit)
    monkeypatch.setattr(app, "_bright_fade", {"overridden": set(), "fading": False})
    assert app.fade_brightness_live("0", 2, wait=False)["success"] is True
    assert app._bright_fade["fading"] is True and app._bright_fade["channels"] == {1, 4}
    assert {1, 4} <= app._server_driven_channels()


def test_the_flash_strobe_drives_its_channels(monkeypatch):
    _quiet_server(monkeypatch, _flash_strobe={"gen": 3, "hz": 8.0, "levels": {12: 255, 13: 255}})
    assert app._server_driven_channels() == {12, 13}


# --- a blackout racing a chase start --------------------------------------------

@pytest.fixture
def chase_start(monkeypatch):
    """_start_chase_by_ref against a QLC+ whose calls are recorded. *during*
    runs inside the named call, the way another request runs on the hub
    while this one waits on QLC+."""
    chase = _workspace(monkeypatch)
    calls, events, during = [], [], {}
    monkeypatch.setattr(app, "MOCK_DMX", False)
    monkeypatch.setattr(app, "_find_function_element", lambda ref, function_type=None: chase)
    monkeypatch.setattr(app, "_emit", lambda name, payload=None: events.append(name))
    monkeypatch.setattr(app, "_emit_cue_stack_state", lambda: None)
    monkeypatch.setattr(app, "_qlc_started_chases", set())
    monkeypatch.setattr(app, "_fade_gen", 0)
    monkeypatch.setitem(app._stack_rt, "blackout", False)
    _quiet_server(monkeypatch)

    def send_status(fid, running):
        calls.append(("start" if running else "stop", fid))
        during.pop("start" if running else "stop", lambda: None)()
        return True, "QLC+API|getFunctionStatus|" + ("Running" if running else "Stopped")

    def run(coro, timeout=10):
        coro.close()
        calls.append(("hand_over",))
        during.pop("hand_over", lambda: None)()
        return [] if app._fade_gen else [1, 2]
    monkeypatch.setattr(app, "_send_function_status", send_status)
    monkeypatch.setattr(app, "_qlc_run", run)
    monkeypatch.setattr(app, "set_channel_values", lambda pairs: calls.append(("write", sorted(pairs))) or True)
    return calls, events, during


def _blackout():
    """What a full blackout does that the chase start can see."""
    app._fade_gen += 1
    for fid in sorted(app._qlc_started_chases):         # the chases it knows of, as _stop_qlc_chases does
        app.set_function_status(fid, running=False)
    app._stack_rt["blackout"] = True


def test_a_plain_start_hands_over_and_ends_the_blackout_flag(chase_start):
    calls, events, _during = chase_start
    app._stack_rt["blackout"] = True
    result, status = app._start_chase_by_ref("4")
    assert status == 200 and result["success"] is True and result["released_channels"] == [1, 2]
    assert calls == [("start", 4), ("hand_over",)]
    assert events == ["chase_started"] and app._stack_rt["blackout"] is False
    assert app._qlc_started_chases == {4}


def test_a_blackout_during_the_start_stops_the_chase(chase_start):
    # The blackout looked for chases to stop before this one was listed.
    calls, events, during = chase_start
    during["start"] = _blackout
    result, _status = app._start_chase_by_ref("4")
    assert result["success"] is False and "blackout" in result["error"].lower()
    assert calls == [("start", 4), ("stop", 4)]            # no hand-over
    assert events == [] and app._stack_rt["blackout"] is True
    assert app._qlc_started_chases == set()


def test_a_blackout_during_the_hand_over_keeps_the_rig_dark(chase_start, monkeypatch):
    calls, events, during = chase_start

    def blackout_after_the_resets():
        _blackout()
    during["hand_over"] = blackout_after_the_resets
    # The resets had gone out before the blackout landed.
    real_run = app._qlc_run

    def run(coro, timeout=10):
        real_run(coro, timeout)
        return [1, 2]
    monkeypatch.setattr(app, "_qlc_run", run)
    result, _status = app._start_chase_by_ref("4")
    assert result["success"] is False and result["released_channels"] == []
    assert ("write", [(1, 0), (2, 0)]) in calls            # what the chase was given goes back to 0
    assert calls.count(("stop", 4)) >= 1
    assert events == [] and app._stack_rt["blackout"] is True
    assert app._qlc_started_chases == set()


def test_a_failed_start_hands_nothing_over(chase_start, monkeypatch):
    calls, events, _during = chase_start
    monkeypatch.setattr(app, "_send_function_status", lambda fid, running: (False, "TimeoutError"))
    result, _status = app._start_chase_by_ref("4")
    assert result["success"] is False and calls == [] and events == []


# --- a chase handed over while a channel is under test ---------------------------

def test_a_chase_that_takes_the_channel_under_test_gets_it_at_release(monkeypatch):
    chase = _workspace(monkeypatch)                      # uses channels 1, 2, 3, 526
    monkeypatch.setattr(app, "MOCK_DMX", False)
    _quiet_server(monkeypatch, _channel_test={"channel": 2, "previous": 10, "value": 255, "timer": None,
                                              "qlc_owned": False})

    def run(coro, timeout=10):
        coro.close()
        return [1, 3]                                    # 2 was skipped: the test is driving it
    monkeypatch.setattr(app, "_qlc_run", run)
    assert app._hand_over_to_chase(chase, 4) == [1, 3]
    assert app._channel_test["qlc_owned"] is True


@pytest.mark.parametrize("result, channel", [(None, 2), ([1, 3], 40)])
def test_the_test_keeps_its_way_out_otherwise(monkeypatch, result, channel):
    # Nothing was handed over, or the chase doesn't use the channel under test.
    chase = _workspace(monkeypatch)
    monkeypatch.setattr(app, "MOCK_DMX", False)
    _quiet_server(monkeypatch, _channel_test={"channel": channel, "previous": 10, "value": 255, "timer": None,
                                              "qlc_owned": False})

    def run(coro, timeout=10):
        coro.close()
        return result
    monkeypatch.setattr(app, "_qlc_run", run)
    app._hand_over_to_chase(chase, 4)
    assert app._channel_test["qlc_owned"] is False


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
