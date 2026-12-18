"""A full blackout drops the cues a timeline had already queued.

A running timeline hands each due cue to its hub lane, where it can wait
behind a slow QLC+. The blackout pauses the timeline, but a cue already in
the lane used to run after it and light the rig again.
"""
import asyncio

import pytest

# Every cue action that can bring light up.
LIGHTING_CUES = [
    ("activate_scene", {"scene": "Warm"}),
    ("apply_palette", {"palette": "Red"}),
    ("palette", {"colors": ["red"]}),
    ("adjust_color", {"color": "red", "intensity": "200"}),
    ("adjust_brightness", {"value": "+50"}),
    ("color_temperature", {"kelvin": 3200}),
    ("fade", {"target": 255, "duration": 2}),
    ("strobe", {"rate": 10}),
    ("apply_template", {"template": "warm"}),
    ("generate_scene", {"description": "sunset"}),
    ("start_effect", {"effect": "Pulse"}),
    ("audio_react", {}),
]


@pytest.fixture
def rig(flask_client, monkeypatch):
    import app as app_module
    client, _recorded = flask_client
    monkeypatch.setattr(app_module, "_qlc_submit", lambda coro: coro.close())
    fired = []
    real = app_module.execute_lighting_action

    def execute(action_data, target_groups=None, *, from_cue_list=False):
        fired.append(action_data["action"])
        if action_data["action"] == "blackout":
            return real(action_data, target_groups, from_cue_list=from_cue_list)
        return {"success": True}
    monkeypatch.setattr(app_module, "execute_lighting_action", execute)
    # A slow cue's own thread would race the assertions: run it inline.
    monkeypatch.setattr(app_module, "SLOW_CUE_ACTIONS", frozenset())
    yield app_module, fired
    app_module._do_blackout()


def queue(app_module, cues, cue_list_id=7):
    """Play a timeline through, and return the calls it
    queued on its hub lane without running them (a slow QLC+ ahead)."""
    queued, t = [], [100.0]

    async def sleep(seconds):
        t[0] += seconds

    with pytest.MonkeyPatch.context() as m:
        m.setattr(app_module, "_call_on_hub_in_order", lambda _lane, *call: queued.append(call))
        asyncio.run(app_module._run_cue_list_async(cue_list_id, cues, now=lambda: t[0], sleep=sleep))
    assert len(queued) == len(cues)
    return queued


def run(queued):
    for fn, *args in queued:
        fn(*args)


def cue(action, parameters=None, at_ms=10):
    return {"at_ms": at_ms, "action": action, "parameters": parameters or {}}


@pytest.mark.parametrize("action,parameters", LIGHTING_CUES, ids=[a for a, _ in LIGHTING_CUES])
def test_a_cue_queued_before_a_blackout_never_fires(rig, action, parameters):
    app_module, fired = rig
    queued = queue(app_module, [cue(action, parameters)])
    app_module._do_blackout()
    run(queued)
    assert fired == []


def test_cues_queued_after_the_blackout_fire(rig):
    """A GO or a resume after the blackout queues its cues afresh."""
    app_module, fired = rig
    app_module._do_blackout()
    run(queue(app_module, [cue("activate_scene", {"scene": "Warm"})]))
    assert fired == ["activate_scene"]


def test_without_a_blackout_queued_cues_fire(rig):
    app_module, fired = rig
    run(queue(app_module, [cue("activate_scene", {"scene": "Warm"}), cue("fade", {"target": 255})]))
    assert fired == ["activate_scene", "fade"]


def test_the_timelines_own_blackout_cue_is_part_of_the_show(rig):
    """A blackout cue doesn't count as a blackout: the cues behind it fire."""
    app_module, fired = rig
    run(queue(app_module, [cue("blackout"), cue("activate_scene", {"scene": "Warm"}, at_ms=20)]))
    assert fired == ["blackout", "activate_scene"]


def test_a_blackout_the_player_raced_drops_the_cue(rig):
    """The player read the clock just before the blackout paused it, and
    queued the cue just after: the cue still counts as asked for before."""
    app_module, fired = rig
    queued, entry, t = [], {}, [100.0]
    real_due = app_module.cue_transport.due_indexes

    def due(*a, **k):
        out = real_due(*a, **k)
        if out:
            app_module._active_cue_lists[7] = entry
            app_module._do_blackout()           # between the clock read and the queueing
        return out

    async def sleep(seconds):
        if queued:
            raise RuntimeError("done")          # the player reports it and ends
        t[0] += 0.02

    with pytest.MonkeyPatch.context() as m:
        m.setattr(app_module.cue_transport, "due_indexes", due)
        m.setattr(app_module, "_call_on_hub_in_order", lambda _lane, *call: queued.append(call))
        asyncio.run(app_module._run_cue_list_async(
            7, [cue("activate_scene", {"scene": "Warm"}, at_ms=10)],
            now=lambda: t[0], sleep=sleep, entry=entry))
    assert len(queued) == 1
    run(queued)
    assert fired == []


class TestStackTimelineFollow:
    """A stack cue's timeline ends and its follow is queued on the timeline's
    lane (behind its cues): a blackout before it runs keeps the stack put."""

    def follow(self, app_module, monkeypatch):
        gone = []
        monkeypatch.setattr(app_module, "_cue_stack_go", lambda *a, **k: gone.append(a))
        monkeypatch.setattr(app_module, "_call_on_hub", lambda fn, *a, **k: None)
        monkeypatch.setitem(app_module._stack_rt, "stack_id", 3)
        monkeypatch.setitem(app_module._stack_rt, "following", False)
        monkeypatch.setitem(app_module._stack_rt, "timeline", {"cue_list_id": 7})
        run_id = app_module._stack_rt["run"]
        entry = {"clock": app_module.cue_transport.new_clock(0, app_module._transport_now())}
        queued = []
        with pytest.MonkeyPatch.context() as m:
            m.setattr(app_module, "_call_on_hub_in_order", lambda _lane, *call: queued.append(call))
            asyncio.run(app_module._run_cue_stack_timeline_async(
                run_id, {"follow_ms": 0}, entry, 0))
        assert len(queued) == 1
        return queued, gone

    def test_a_blackout_drops_the_queued_follow(self, rig, monkeypatch):
        app_module, _fired = rig
        queued, gone = self.follow(app_module, monkeypatch)
        app_module._do_blackout()
        run(queued)
        assert gone == []

    def test_without_one_the_follow_goes(self, rig, monkeypatch):
        app_module, _fired = rig
        queued, gone = self.follow(app_module, monkeypatch)
        run(queued)
        assert gone == [(3, "next")]
