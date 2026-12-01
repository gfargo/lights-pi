"""show_state.py: what's saved about the running show and what a restart
can bring back."""
import json

import show_state


def _state(**kw):
    base = dict(stack_id=2, cue_id="c7", blackout=False, effect_ids=[5, 3],
                cue_lists=[{"id": 4, "pos_ms": 83000.7, "paused": False}], now=1000.0)
    base.update(kw)
    return show_state.capture(**base)


STACKS = [{"id": 2, "name": "Act 1", "cues": [{"id": "c1", "number": 1}, {"id": "c7", "number": 7}]}]
EFFECTS = [{"id": 3, "name": "Wave"}, {"id": 5, "name": "Rainbow"}]
LISTS = [{"id": 4, "name": "Song"}]


def _plan(state, now=1060.0, **kw):
    return show_state.resume_plan(state, now=now, stacks=kw.get("stacks", STACKS),
                                  effects=kw.get("effects", EFFECTS), cue_lists=kw.get("cue_lists", LISTS))


def test_capture_shape():
    s = _state()
    assert s["stack"] == {"id": 2, "cue_id": "c7"}
    assert s["effects"] == [3, 5]
    assert s["cue_lists"] == [{"id": 4, "pos_ms": 83000, "paused": False}]
    assert s["version"] == show_state.VERSION and s["saved_at"] == 1000.0


def test_capture_without_a_cue_has_no_stack():
    assert _state(cue_id=None)["stack"] is None
    assert _state(stack_id=None)["stack"] is None


def test_fingerprint_follows_a_playing_list_in_steps():
    a = _state(now=1000.0, cue_lists=[{"id": 4, "pos_ms": 80500, "paused": False}])
    b = _state(now=1002.0, cue_lists=[{"id": 4, "pos_ms": 82500, "paused": False}])
    c = _state(now=1005.0, cue_lists=[{"id": 4, "pos_ms": 85500, "paused": False}])
    assert show_state.fingerprint(a) == show_state.fingerprint(b)       # a second or two: no rewrite
    assert show_state.fingerprint(a) != show_state.fingerprint(c)       # crossed a 5 s step


def test_fingerprint_sees_a_jump_pause_and_cue_change():
    a = _state()
    assert show_state.fingerprint(a) != show_state.fingerprint(
        _state(cue_lists=[{"id": 4, "pos_ms": 20000, "paused": False}]))
    assert show_state.fingerprint(a) != show_state.fingerprint(
        _state(cue_lists=[{"id": 4, "pos_ms": 83000, "paused": True}]))
    assert show_state.fingerprint(a) != show_state.fingerprint(_state(cue_id="c1"))
    assert show_state.fingerprint(a) != show_state.fingerprint(_state(blackout=True))
    assert show_state.fingerprint(a) != show_state.fingerprint(_state(effect_ids=[3]))


def test_paused_list_counts_by_position():
    a = _state(cue_lists=[{"id": 4, "pos_ms": 5000, "paused": True}], now=1000)
    b = _state(cue_lists=[{"id": 4, "pos_ms": 5000, "paused": True}], now=1900)
    assert show_state.fingerprint(a) == show_state.fingerprint(b)


def test_idle():
    assert show_state.is_idle(None)
    assert show_state.is_idle(_state(stack_id=None, effect_ids=[], cue_lists=[]))
    assert not show_state.is_idle(_state(stack_id=None, effect_ids=[], cue_lists=[], blackout=True))


def test_parse_round_trip_and_junk():
    s = _state()
    assert show_state.parse(json.dumps(s)) == s
    assert show_state.parse("not json") is None
    assert show_state.parse("[]") is None
    assert show_state.parse(json.dumps({**s, "version": 99})) is None
    assert show_state.parse(json.dumps({**s, "saved_at": "soon"})) is None


def test_parse_drops_bad_entries():
    raw = {"version": 1, "saved_at": 5, "stack": {"id": "x", "cue_id": "c1"}, "blackout": 1,
           "effects": [1, "2", "x", True], "cue_lists": [{"id": 1, "pos_ms": -5}, {"id": "y"}, "z"]}
    s = show_state.parse(json.dumps(raw))
    assert s["stack"] is None
    assert s["effects"] == [1, 2]
    assert s["cue_lists"] == [{"id": 1, "pos_ms": 0, "paused": False}]
    assert s["blackout"] is True


def test_resume_plan_names_what_still_exists():
    plan = _plan(_state())
    assert plan["stack"] == {"id": 2, "name": "Act 1", "cue_id": "c7", "index": 1, "number": 7}
    assert plan["effects"] == [{"id": 3, "name": "Wave"}, {"id": 5, "name": "Rainbow"}]
    assert plan["cue_lists"] == [{"id": 4, "name": "Song", "pos_ms": 83000, "was_paused": False}]
    assert plan["age_s"] == 60
    assert show_state.needs_action(plan)


def test_resume_plan_skips_deleted_things():
    plan = _plan(_state(), effects=[{"id": 3, "name": "Wave"}], cue_lists=[],
                 stacks=[{"id": 2, "name": "Act 1", "cues": [{"id": "c1", "number": 1}]}])
    assert plan["stack"] is None
    assert plan["effects"] == [{"id": 3, "name": "Wave"}]
    assert plan["cue_lists"] == []


def test_resume_plan_none_when_old_idle_or_gone():
    assert _plan(_state(), now=1000 + show_state.MAX_AGE_S + 1) is None
    assert _plan(_state(stack_id=None, effect_ids=[], cue_lists=[])) is None
    assert _plan(_state(), stacks=[], effects=[], cue_lists=[]) is None
    assert _plan(None) is None


def test_stack_only_needs_no_resume():
    plan = _plan(_state(effect_ids=[], cue_lists=[]))
    assert plan["stack"]["number"] == 7
    assert not show_state.needs_action(plan)


def test_blackout_alone_is_reported():
    plan = _plan(_state(stack_id=None, effect_ids=[], cue_lists=[], blackout=True))
    assert plan["blackout"] is True and not show_state.needs_action(plan)


def test_fresh():
    s = _state()
    assert show_state.fresh(s, 1001)
    # The Pi 3 has no RTC: after a cold boot its clock can be behind the last
    # save. That is still the interrupted show (#163).
    assert show_state.fresh(s, 999)
    assert show_state.fresh(s, s["saved_at"] - 3600)
    assert not show_state.fresh(s, s["saved_at"] + show_state.MAX_AGE_S + 1)
    assert not show_state.fresh(None, 1001)


def test_plan_age_is_never_negative_when_clock_is_behind():
    s = _state()
    plan = show_state.resume_plan(s, now=s["saved_at"] - 120, stacks=[], effects=[{"id": 3, "name": "Wave"}],
                                  cue_lists=[])
    assert plan is not None and plan["age_s"] == 0
