"""Cue lists run on a clock that only goes forward (#411). The Pi has no RTC:
NTP steps the wall clock by minutes or hours some time after a cold boot,
and a run timed on the wall clock then fired every remaining cue at once
(stepped forward) or froze (stepped back)."""
import asyncio
import time

import app as app_module
import pytest
from cue_transport import new_clock

HOUR = 3600.0


@pytest.fixture
def wall_step(monkeypatch):
    """Step the wall clock by *seconds* from now on; monotonic time is untouched."""
    real = time.time

    def step(seconds):
        monkeypatch.setattr(app_module.time, "time", lambda: real() + seconds)
    return step


@pytest.mark.parametrize("step", [HOUR, -HOUR])
def test_a_running_lists_position_ignores_a_wall_clock_step(wall_step, step):
    entry = {"clock": new_clock(5000, app_module._transport_now())}
    wall_step(step)
    pos = app_module._cue_list_runtime(entry)["elapsed_ms"]
    assert 5000 <= pos < 6000


def test_pause_and_resume_after_a_wall_clock_step_keep_the_position(wall_step, monkeypatch):
    entry = {"clock": new_clock(8000, app_module._transport_now())}
    monkeypatch.setitem(app_module._active_cue_lists, 991, entry)
    wall_step(HOUR)
    paused = app_module._cue_list_transport(991, "pause")
    assert paused["paused"] and 8000 <= paused["elapsed_ms"] < 9000
    wall_step(-HOUR)
    resumed = app_module._cue_list_transport(991, "resume")
    assert not resumed["paused"] and 8000 <= resumed["elapsed_ms"] < 9000


def test_the_saved_show_state_keeps_wall_time_but_positions_ignore_it(wall_step, monkeypatch):
    monkeypatch.setitem(app_module._active_cue_lists, 992, {"clock": new_clock(12_000, app_module._transport_now())})
    before = time.time()
    wall_step(HOUR)
    state = app_module._show_state_now()
    assert state["saved_at"] >= before + HOUR - 5           # stamped with the (stepped) wall time
    pos = next(cl["pos_ms"] for cl in state["cue_lists"] if cl["id"] == 992)
    assert 12_000 <= pos < 13_000


def test_the_runner_does_not_fire_later_cues_when_the_wall_clock_jumps(wall_step, monkeypatch):
    """The real runner with its default clock: a one-hour step on the wall
    clock after the first tick must not fire the cues at 60 s and 120 s."""
    fired = []
    cues = [{"at_ms": t, "action": "blackout", "parameters": {}} for t in (0, 60_000, 120_000)]
    entry = {"clock": new_clock(0, app_module._transport_now()), "end_ms": 0}
    ticks = {"n": 0}

    async def sleep(_s):
        ticks["n"] += 1
        if ticks["n"] == 1:
            wall_step(HOUR)
        if ticks["n"] >= 3:
            raise asyncio.CancelledError
        await asyncio.sleep(0)

    # The cue itself, not the call that carries it to the hub: how a cue gets
    # there is not this test's business (#412 changes it).
    monkeypatch.setattr(app_module, "_fire_cue", lambda _cl_id, idx, *_a, **_k: fired.append(idx))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(app_module._run_cue_list_async(993, cues, sleep=sleep, entry=entry))
    assert fired == [0]
