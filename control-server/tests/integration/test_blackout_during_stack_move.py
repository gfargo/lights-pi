"""A blackout that lands during a cue stack move wins (#457).

Blackout never takes the move lock, so it can run while a move waits on QLC+
for its effects, before the move has started its fade. The move used to carry
on: the new cue faded up a moment after the blackout, with Show mode still
saying BLACKOUT. A GO queued behind that move also ran afterwards.
"""
import pytest

from .test_cue_stack_timelines import _ok, _timeline, rig  # noqa: F401  (rig is a fixture)
from .test_stack_moves_one_at_a_time import SETTLE_S, WAIT_S, _Gate, _in_thread, _stack


def _blackout_mid_move(app_module, monkeypatch, where, move):
    """Run *move* until it waits in app.<where>, black out, then let it finish."""
    gate = _Gate()
    monkeypatch.setattr(app_module, where, gate)
    thread, out = _in_thread(*move)
    assert gate.entered.wait(WAIT_S), f"the move never reached {where}"
    result = app_module._do_blackout(None)
    assert result["success"]
    gate.open()
    thread.join(WAIT_S)
    assert not thread.is_alive()
    if "error" in out:
        raise out["error"]
    return out["result"]


class TestBlackoutDuringAMove:
    @pytest.mark.parametrize("where", ["_cue_stack_effects", "_cue_stack_leave_timeline"])
    def test_the_move_does_not_fade_up_afterwards(self, rig, monkeypatch, where):  # noqa: F811
        client, app_module, handles = rig
        sid = _stack(client)["id"]
        app_module._cue_stack_go(sid, "next")
        before = len(handles)
        state, err, status = _blackout_mid_move(app_module, monkeypatch, where,
                                                (app_module._cue_stack_go, sid, "next"))
        assert status == 200 and err is None
        assert len(handles) == before, "the move started a fade after the blackout"
        assert app_module._stack_task is None
        assert state["blackout"] is True
        assert state["current"]["number"] == 2          # on the new cue, nothing running
        assert app_module._cue_stack_state()["fade"] is None

    def test_a_go_after_the_blackout_lights_the_next_cue(self, rig, monkeypatch):  # noqa: F811
        client, app_module, handles = rig
        sid = _stack(client)["id"]
        _blackout_mid_move(app_module, monkeypatch, "_cue_stack_effects", (app_module._cue_stack_go, sid, "next"))
        before = len(handles)
        state, err, status = app_module._cue_stack_go(sid, "next")
        assert status == 200 and err is None
        assert len(handles) == before + 1
        assert state["blackout"] is False and state["current"]["number"] == 2

    def test_a_go_queued_behind_the_move_is_dropped(self, rig, monkeypatch):  # noqa: F811
        """GO, GO, blackout: the second GO was waiting for the first when the
        blackout came in, and must not run once the first lets go."""
        client, app_module, handles = rig
        sid = _stack(client)["id"]
        gate = _Gate()
        monkeypatch.setattr(app_module, "_cue_stack_effects", gate)
        a, a_out = _in_thread(app_module._cue_stack_go, sid, "next")
        assert gate.entered.wait(WAIT_S)
        b, b_out = _in_thread(app_module._cue_stack_go, sid, "next")
        b.join(SETTLE_S)                                # now waiting on the lock
        assert b.is_alive()
        app_module._do_blackout(None)
        gate.open()
        a.join(WAIT_S)
        b.join(WAIT_S)
        assert "error" not in a_out and "error" not in b_out
        assert b_out["result"][2] == 409 and "blackout" in b_out["result"][1].lower()
        state = app_module._cue_stack_state()
        assert state["current"]["number"] == 1 and state["blackout"] is True
        assert handles == [] and app_module._stack_task is None

    def test_a_follow_handed_over_before_the_blackout_does_nothing(self, rig):  # noqa: F811
        client, app_module, handles = rig
        sid = _stack(client)["id"]
        app_module._cue_stack_go(sid, "next")
        run = app_module._stack_rt["run"]
        app_module._do_blackout(None)
        app_module._cue_stack_follow(run)
        state = app_module._cue_stack_state()
        assert state["current"]["number"] == 1 and state["blackout"] is True
        assert len(handles) == 1


class TestTimelineCues:
    def test_a_timelines_own_blackout_cue_does_not_stop_its_go(self, rig):  # noqa: F811
        """The timeline's first cue is a blackout. That is part of the show,
        not the operator's blackout: the timeline keeps running."""
        client, app_module, _ = rig
        cl = _timeline(client, "Song")
        sid = _stack(client, [{"number": 1, "timeline": cl["id"]}])["id"]
        state, err, status = app_module._cue_stack_go(sid, "next")
        assert status == 200 and err is None
        entry = app_module._active_cue_lists.get(cl["id"])
        assert entry is not None and not entry["clock"]["paused"]
        assert state["timeline"] is not None

    def test_a_blackout_before_the_timeline_starts_keeps_it_from_starting(self, rig, monkeypatch):  # noqa: F811
        client, app_module, _ = rig
        cl = _timeline(client, "Song")
        sid = _stack(client, [{"number": 1, "timeline": cl["id"]}])["id"]
        state, err, status = _blackout_mid_move(app_module, monkeypatch, "_cue_stack_effects",
                                                (app_module._cue_stack_go, sid, "next"))
        assert status == 200
        assert cl["id"] not in app_module._active_cue_lists
        assert state["blackout"] is True and state["current"]["number"] == 1
