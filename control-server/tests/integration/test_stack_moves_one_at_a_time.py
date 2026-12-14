"""Cue stack moves run one at a time (#454).

A move reads where the stack is, does work that can wait on QLC+ (stopping
the timeline it leaves, the cue's effects) and only then stores the new
position and starts its fade. A second move that ran during that wait
stepped from the same cue: two GOs moved one cue, or the earlier cue's fade
ended up as the live one.

Here the wait is a gate: the first move stops inside it, on its own thread,
while a second thread makes its move. (Under eventlet the two are greenlets
and the wait is the tpool call inside set_channel_values; the lock is the
same green-or-plain threading.RLock either way.)
"""
import threading
import time

import pytest

from .test_cue_stack_timelines import _ok, rig  # noqa: F401  (rig is a fixture)

WAIT_S = 5          # far longer than any move here takes
SETTLE_S = 0.3      # long enough for an unguarded second move to finish


class _Gate:
    """Stands in for a call that waits on QLC+: the first caller stops in it
    until open() and every later caller passes straight through."""

    def __init__(self):
        self.entered = threading.Event()
        self._open = threading.Event()
        self._used = False

    def __call__(self, *_args, **_kwargs):
        if self._used:
            return []
        self._used = True
        self.entered.set()
        assert self._open.wait(WAIT_S), "the gate was never opened"
        return []

    def open(self):
        self._open.set()


def _in_thread(fn, *args, **kwargs):
    out: dict = {}

    def run():
        try:
            out["result"] = fn(*args, **kwargs)
        except Exception as exc:        # noqa: BLE001 - handed back to the test
            out["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, out


def _stack(client, cues=None):
    cues = cues or [{"number": n, "look": {"values": {"1": n * 10}}, "fade_ms": 0} for n in (1, 2, 3, 4)]
    return _ok(client.post("/api/cue_stacks", json={"name": "Overlap", "cues": cues}))["cue_stack"]


def _overlap(app_module, monkeypatch, where, first, second):
    """Run *first* until it waits in app.<where>, let *second* have its turn,
    then let *first* finish. Returns both outcomes."""
    gate = _Gate()
    monkeypatch.setattr(app_module, where, gate)
    a, a_out = _in_thread(*first)
    assert gate.entered.wait(WAIT_S), f"the first move never reached {where}"
    b, b_out = _in_thread(*second)
    b.join(SETTLE_S)                    # without the lock it is done by now
    gate.open()
    a.join(WAIT_S)
    b.join(WAIT_S)
    assert not a.is_alive() and not b.is_alive(), "a move never came back (deadlock?)"
    for out in (a_out, b_out):
        if "error" in out:
            raise out["error"]
    return a_out["result"], b_out["result"]


def _live_fade_cue(app_module):
    """The cue number of the fade the stack holds as its running task."""
    return app_module._stack_task.coro.cr_frame.f_locals["cue"]["number"]


class TestTwoMovesOverlap:
    def test_two_gos_move_two_cues(self, rig, monkeypatch):  # noqa: F811
        """The second GO arrives while the first is still stopping what the
        last cue ran, before it has stored the new position."""
        client, app_module, _ = rig
        sid = _stack(client)["id"]
        go = (app_module._cue_stack_go, sid, "next")
        first, second = _overlap(app_module, monkeypatch, "_cue_stack_leave_timeline", go, go)
        assert first[2] == 200 and second[2] == 200
        state = app_module._cue_stack_state()
        assert state["current"]["number"] == 2 and state["fired"] == 2
        assert _live_fade_cue(app_module) == 2

    def test_the_later_go_owns_the_fade(self, rig, monkeypatch):  # noqa: F811
        """The second GO arrives while the first waits on its effects, after
        the position is stored: the first must not start its fade after (and
        over) the second's."""
        client, app_module, _ = rig
        sid = _stack(client)["id"]
        go = (app_module._cue_stack_go, sid, "next")
        _overlap(app_module, monkeypatch, "_cue_stack_effects", go, go)
        assert app_module._cue_stack_state()["current"]["number"] == 2
        assert _live_fade_cue(app_module) == 2

    def test_the_same_press_twice_is_refused_once(self, rig, monkeypatch):  # noqa: F811
        """Two presses that name the same current cue: the from guard lets
        one through, however close together they land."""
        client, app_module, _ = rig
        sid = _stack(client)["id"]
        press = (lambda: app_module._cue_stack_go(sid, "next", expect_from=None),)
        first, second = _overlap(app_module, monkeypatch, "_cue_stack_leave_timeline", press, press)
        assert sorted((first[2], second[2])) == [200, 409]
        refused = first if first[2] == 409 else second
        assert "moved on" in refused[1] and refused[0]["current"]["number"] == 1
        state = app_module._cue_stack_state()
        assert state["current"]["number"] == 1 and state["fired"] == 1

    def test_back_and_go_overlapping_net_to_nothing(self, rig, monkeypatch):  # noqa: F811
        client, app_module, _ = rig
        sid = _stack(client)["id"]
        for _ in range(2):
            app_module._cue_stack_go(sid, "next")
        _overlap(app_module, monkeypatch, "_cue_stack_leave_timeline",
                 (app_module._cue_stack_go, sid, "back"), (app_module._cue_stack_go, sid, "next"))
        assert app_module._cue_stack_state()["current"]["number"] == 2
        assert _live_fade_cue(app_module) == 2

    def test_a_release_waits_for_the_go_it_overlaps(self, rig, monkeypatch):  # noqa: F811
        """Release lands during a GO: the GO finishes, then the stack is
        released, rather than the GO putting the position back afterwards."""
        client, app_module, _ = rig
        sid = _stack(client)["id"]
        _overlap(app_module, monkeypatch, "_cue_stack_leave_timeline",
                 (app_module._cue_stack_go, sid, "next"), (app_module._cue_stack_release,))
        assert app_module._cue_stack_state()["active"] is False
        assert app_module._stack_rt["cue_id"] is None


class TestFollowOverlap:
    def test_a_follow_that_lands_during_a_go_does_nothing(self, rig, monkeypatch):  # noqa: F811
        """The follow's run is still current when it arrives (the GO has not
        stored anything yet), but by its turn the stack has moved on."""
        client, app_module, _ = rig
        sid = _stack(client)["id"]
        app_module._cue_stack_go(sid, "next")
        run = app_module._stack_rt["run"]
        _overlap(app_module, monkeypatch, "_cue_stack_leave_timeline",
                 (app_module._cue_stack_go, sid, "next"), (app_module._cue_stack_follow, run))
        state = app_module._cue_stack_state()
        assert state["current"]["number"] == 2 and state["fired"] == 2

    def test_a_follow_on_its_own_still_goes(self, rig):  # noqa: F811
        client, app_module, _ = rig
        sid = _stack(client)["id"]
        app_module._cue_stack_go(sid, "next")
        app_module._cue_stack_follow(app_module._stack_rt["run"])
        assert app_module._cue_stack_state()["current"]["number"] == 2

    def test_a_stale_follow_still_does_nothing(self, rig):  # noqa: F811
        client, app_module, _ = rig
        sid = _stack(client)["id"]
        app_module._cue_stack_go(sid, "next")
        stale = app_module._stack_rt["run"]
        app_module._cue_stack_go(sid, "next")
        app_module._cue_stack_follow(stale)
        assert app_module._cue_stack_state()["current"]["number"] == 2


class TestTheLockIsLetGo:
    """Whatever a move does, the next one (from another thread) gets in."""

    def _next_move_gets_in(self, app_module, sid):
        thread, out = _in_thread(app_module._cue_stack_go, sid, "next")
        thread.join(WAIT_S)
        assert not thread.is_alive(), "the lock was never released"
        return out["result"]

    def test_after_a_refused_move(self, rig):  # noqa: F811
        client, app_module, _ = rig
        sid = _stack(client)["id"]
        assert app_module._cue_stack_go(sid, "back")[2] == 409                  # already on the first cue
        assert app_module._cue_stack_go(sid, "next", cue_ref=99)[2] == 404
        assert app_module._cue_stack_go(sid, "next", expect_from=12345)[2] == 409
        assert app_module._cue_stack_go("no such stack")[2] == 404
        assert self._next_move_gets_in(app_module, sid)[0]["current"]["number"] == 1

    def test_after_a_move_that_raises(self, rig, monkeypatch):  # noqa: F811
        client, app_module, _ = rig
        sid = _stack(client)["id"]

        def boom(_cue):
            raise RuntimeError("QLC+ went away")

        with monkeypatch.context() as patch:
            patch.setattr(app_module, "_cue_stack_effects", boom)
            with pytest.raises(RuntimeError):
                app_module._cue_stack_go(sid, "next")
        assert self._next_move_gets_in(app_module, sid)[2] == 200

    def test_after_a_release_and_a_follow(self, rig):  # noqa: F811
        client, app_module, _ = rig
        sid = _stack(client)["id"]
        app_module._cue_stack_go(sid, "next")
        app_module._cue_stack_follow(app_module._stack_rt["run"])
        app_module._cue_stack_release()
        assert self._next_move_gets_in(app_module, sid)[0]["current"]["number"] == 1

    def test_a_move_inside_a_move_does_not_block_itself(self, rig, monkeypatch):  # noqa: F811
        """A snapshot restore or a deleted stack releases from inside other
        work; a follow GOes from inside its own check."""
        client, app_module, _ = rig
        sid = _stack(client)["id"]

        def nested():
            with app_module._stack_move_lock:
                app_module._cue_stack_go(sid, "next")
                return app_module._cue_stack_release()

        thread, out = _in_thread(nested)
        thread.join(WAIT_S)
        assert not thread.is_alive() and out["result"]["active"] is False


class TestGoDoesNotWaitOnAFade:
    def test_a_go_during_a_long_fade_is_immediate(self, rig):  # noqa: F811
        """The lock covers the move, not the fade or follow it starts (those
        run as a task on the QLC+ loop): a GO pressed mid-fade goes now."""
        client, app_module, handles = rig
        cues = [{"number": n, "look": {"values": {"1": n * 10}}, "fade_ms": 60_000, "follow": "30s"} for n in (1, 2, 3)]
        sid = _stack(client, cues)["id"]
        app_module._cue_stack_go(sid, "next")           # a minute's fade, never run here
        assert app_module._stack_task is handles[-1]
        t0 = time.monotonic()
        thread, out = _in_thread(app_module._cue_stack_go, sid, "next")
        thread.join(WAIT_S)
        assert not thread.is_alive() and time.monotonic() - t0 < 1
        assert out["result"][0]["current"]["number"] == 2
