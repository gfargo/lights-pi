"""trigger_bindings.py: checking, matching, Learn and the runner (pure)."""
import pytest
import trigger_bindings as tb

TRIGGERS = {
    "midi_note": [{"id": "number", "type": "number"}, {"id": "channel", "type": "number"},
                  {"id": "value", "type": "number"}, {"id": "port"}, {"id": "pressed", "type": "bool"}],
    "midi_control": [{"id": "number", "type": "number"}, {"id": "channel", "type": "number"},
                     {"id": "value", "type": "number"}, {"id": "port"}],
    "osc_message": [{"id": "address"}, {"id": "value", "type": "number"}, {"id": "text"}, {"id": "from"}],
    "obs.scene": [{"id": "scene"}, {"id": "studio", "type": "bool"}, {"id": "level", "type": "number"}],
}
ACTIONS = {
    "scene": [{"id": "scene"}, {"id": "fade"}],
    "grand_master": [{"id": "percent", "type": "number"}],
    "blackout": [],
    "obs.mute": [{"id": "on", "type": "bool"}],
}


def binding(**over):
    raw = {"trigger": {"id": "midi_note", "match": {"number": 36, "channel": 1, "pressed": True}},
           "action": {"id": "scene", "values": {"scene": "Warm"}}}
    raw.update(over)
    return tb.parse_binding(raw, TRIGGERS, ACTIONS)


def event(tid, **values):
    return {"id": tid, "extension": None, "at": 0, "values": values}


# ── checking ─────────────────────────────────────────────────────────────

def test_a_binding_is_checked_and_given_an_id():
    b = binding(name="  GO   pad ")
    assert b["id"].startswith("b") and b["name"] == "GO pad" and b["enabled"] is True
    assert b["trigger"] == {"id": "midi_note", "match": {"number": 36, "channel": 1, "pressed": True}}
    assert b["action"] == {"id": "scene", "values": {"scene": "Warm"}}
    assert tb.parse_binding({**b}, TRIGGERS, ACTIONS, binding_id=b["id"])["id"] == b["id"]


@pytest.mark.parametrize("over, says", [
    ({"trigger": {"id": "nope"}}, "No trigger named nope"),
    ({"action": {"id": "nope"}}, "No action named nope"),
    ({"trigger": {"id": "midi_note", "match": {"velocity": 3}}}, "carries no value velocity"),
    ({"trigger": {"id": "midi_note", "match": {"number": "36"}}}, "number must be a number"),
    ({"action": {"id": "scene", "values": {"colour": "red"}}}, "takes no value colour"),
    ({"action": {"id": "grand_master", "values": {"percent": {"from": "port"}}}}, "needs a number"),
    ({"action": {"id": "scene", "values": {"scene": {"from": "value", "scale": [0, 1, 0, 1]}}}}, "only a number"),
    ({"action": {"id": "grand_master", "values": {"percent": {"from": "value", "scale": [5, 5, 0, 1]}}}}, "differ"),
    ({"cooldown_s": -1}, "cooldown_s"),
    ({"enabled": "yes"}, "enabled"),
    ({"colour": 1}, "Unknown field"),
])
def test_what_is_refused(over, says):
    with pytest.raises(ValueError, match=says):
        binding(**over)


def test_blank_values_are_left_out():
    b = binding(trigger={"id": "midi_note", "match": {"number": 36, "channel": None, "port": ""}},
                action={"id": "scene", "values": {"scene": "Warm", "fade": ""}})
    assert b["trigger"]["match"] == {"number": 36} and b["action"]["values"] == {"scene": "Warm"}


def test_load_keeps_good_entries_and_ones_for_a_removed_extension():
    good = binding()
    gone = {**binding(), "id": "b00000001", "action": {"id": "obs.gone", "values": {}}}
    data = {"bindings": [good, gone, {"id": "x"}, "junk", {**good, "id": "../etc"}]}
    assert [b["id"] for b in tb.load(data)] == [good["id"], "b00000001"]
    assert tb.load([]) == [] and tb.load({"bindings": "x"}) == []


# ── matching and values ──────────────────────────────────────────────────

def test_matching():
    b = binding()
    assert tb.matches(b, event("midi_note", number=36, channel=1, pressed=True, value=100, port="Pad"))
    assert tb.matches(b, event("midi_note", number=36.0, channel=1, pressed=True))
    assert not tb.matches(b, event("midi_note", number=36, channel=1, pressed=False))   # the release
    assert not tb.matches(b, event("midi_note", number=36, pressed=True))               # channel unknown
    assert not tb.matches(b, event("midi_control", number=36, channel=1, pressed=True))
    assert not tb.matches({**b, "enabled": False}, event("midi_note", number=36, channel=1, pressed=True))


def test_a_number_never_matches_true_or_false():
    b = binding(trigger={"id": "obs.scene", "match": {"studio": True}})
    assert tb.matches(b, event("obs.scene", studio=True))
    assert not tb.matches(b, event("obs.scene", studio=1))


def test_an_extension_event_with_its_own_id_is_matched_by_full_id():
    b = binding(trigger={"id": "obs.scene", "match": {"scene": "Cam 2"}})
    assert tb.matches(b, {"id": "scene", "extension": "obs", "values": {"scene": "Cam 2"}})
    assert tb.matches(b, {"id": "obs.scene", "extension": "obs", "values": {"scene": "Cam 2"}})


def test_values_from_the_trigger_are_scaled_and_clamped():
    b = binding(trigger={"id": "midi_control", "match": {"number": 7}},
                action={"id": "grand_master", "values": {"percent": {"from": "value", "scale": [0, 127, 0, 100]}}})
    assert tb.action_values(b, {"value": 127}) == {"percent": 100}
    assert tb.action_values(b, {"value": 0}) == {"percent": 0}
    assert tb.action_values(b, {"value": 63.5}) == {"percent": 50}
    assert tb.action_values(b, {"value": 300}) == {"percent": 100}
    assert tb.action_values(b, None) == {}              # a Test with nothing fired yet


def test_text_taken_from_the_trigger():
    b = binding(trigger={"id": "osc_message", "match": {"address": "/scene"}},
                action={"id": "scene", "values": {"scene": {"from": "text"}, "fade": "1s"}})
    assert tb.action_values(b, {"address": "/scene", "text": "Blue"}) == {"scene": "Blue", "fade": "1s"}


# ── Learn ────────────────────────────────────────────────────────────────

def test_learned_keeps_what_names_the_control():
    assert tb.learned(event("midi_note", number=36, channel=2, value=99, port="Pad", pressed=True)) == {
        "id": "midi_note", "match": {"number": 36, "channel": 2, "pressed": True}}
    assert tb.learned(event("midi_control", number=7, channel=1, value=64, port="Pad")) == {
        "id": "midi_control", "match": {"number": 7, "channel": 1}}
    assert tb.learned(event("osc_message", address="/go", value=1.0, **{"from": "10.0.0.2"})) == {
        "id": "osc_message", "match": {"address": "/go"}}
    assert tb.learned({"id": "scene", "extension": "obs", "values": {"scene": "Cam", "studio": False, "level": 3}}) == {
        "id": "obs.scene", "match": {"scene": "Cam", "studio": False}}


def test_learn_takes_the_first_trigger_within_its_time():
    now = [100.0]
    learn = tb.Learn(clock=lambda: now[0])
    learn.heard(event("osc_message", address="/early"))
    assert learn.state() == {"learning": False, "seconds_left": 0.0, "found": None}
    learn.start(30)
    assert learn.state()["learning"]
    learn.heard(event("osc_message", address="/one"))
    learn.heard(event("osc_message", address="/two"))
    assert learn.state() == {"learning": False, "seconds_left": 0.0,
                             "found": {"id": "osc_message", "match": {"address": "/one"}}}
    learn.start(30)
    now[0] += 31
    learn.heard(event("osc_message", address="/late"))
    assert learn.state()["found"] is None
    learn.start(30)
    learn.cancel()
    learn.heard(event("osc_message", address="/after"))
    assert learn.state()["found"] is None


# ── MIDI tab overlap ─────────────────────────────────────────────────────

def test_overlap_with_a_midi_tab_mapping():
    b = binding()                                   # note 36, channel 1 (stored 0 by the MIDI tab)
    assert tb.midi_mapping_overlap(b, [{"input": {"type": "note", "number": 36, "channel": 0}}])
    assert tb.midi_mapping_overlap(b, [{"input": {"type": "note", "number": 36, "channel": None}}])
    assert not tb.midi_mapping_overlap(b, [{"input": {"type": "note", "number": 36, "channel": 1}}])
    assert not tb.midi_mapping_overlap(b, [{"input": {"type": "cc", "number": 36, "channel": 0}}])
    osc = binding(trigger={"id": "osc_message", "match": {"address": "/go"}})
    assert not tb.midi_mapping_overlap(osc, [{"input": {"type": "note", "number": 36}}])


# ── the runner ───────────────────────────────────────────────────────────

class Workers:
    """start() that holds workers until run() is called."""

    def __init__(self):
        self.held = []

    def start(self, fn):
        self.held.append(fn)

    def run(self):
        while self.held:
            self.held.pop(0)()


def test_one_run_at_a_time_and_only_the_last_few_wait():
    workers, ran = Workers(), []
    runner = tb.Runner(workers.start, lambda b, v: ran.append(v["n"]))
    b = binding()
    for n in range(10):
        assert runner.fire(b, {"n": n})
    assert len(workers.held) == 1                   # one worker for the binding
    workers.run()
    assert ran == [6, 7, 8, 9]                      # the older ones were dropped
    assert runner.results[b["id"]]["count"] == 4 and runner.results[b["id"]]["ok"]
    runner.fire(b, {"n": 10})
    workers.run()
    assert ran[-1] == 10


def test_cooldown():
    now = [0.0]
    ran = []
    runner = tb.Runner(lambda fn: fn(), lambda b, v: ran.append(1), clock=lambda: now[0])
    b = binding(cooldown_s=2)
    assert runner.fire(b, {})
    now[0] = 1.5
    assert not runner.fire(b, {})
    now[0] = 2.0
    assert runner.fire(b, {})
    assert len(ran) == 2


def test_a_failing_action_is_noted_not_raised():
    def run(b, v):
        raise RuntimeError("OBS isn't there")
    runner = tb.Runner(lambda fn: fn(), run, wall=lambda: 5.0)
    b = binding()
    runner.fire(b, {})
    assert runner.results[b["id"]] == {"at": 5.0, "ok": False, "message": "RuntimeError: OBS isn't there", "count": 1}
    runner2 = tb.Runner(lambda fn: fn(), lambda b, v: (False, "No such scene"))
    assert runner2.run_now(b, {})["message"] == "No such scene"
    runner2.forget([])
    assert runner2.results == {}


# ── stored bindings are checked again ────────────────────────────────────

@pytest.mark.parametrize("values", [
    {"percent": {"from": "value", "scale": [5, 5, 0, 100]}},
    {"percent": {"from": ["value"]}},
    {"percent": {"from": "constructor", "scale": [0, "x", 0, 1]}},
    {"percent": {"from": "value", "extra": 1}},
    {"percent": [1, 2]},
    {"percent": float("nan")},
    {"Bad Key": 1},
])
def test_load_leaves_out_malformed_values(values):
    b = {"id": "b00000001", "trigger": {"id": "midi_note", "match": {}}, "action": {"id": "grand_master", "values": values}}
    assert tb.load({"bindings": [b]}) == []


def test_load_leaves_out_a_malformed_match_and_keeps_good_ones():
    good = binding(action={"id": "grand_master", "values": {"percent": {"from": "value", "scale": [0, 127, 0, 100]}}})
    bad = {**good, "id": "b00000002", "trigger": {"id": "midi_note", "match": {"number": {"x": 1}}}}
    assert [b["id"] for b in tb.load({"bindings": [bad, good]})] == [good["id"]]
    assert tb.load({"bindings": [good]})[0] == good


def test_scaled_never_divides_by_zero():
    assert tb.scaled(5, [5, 5, 10, 100]) == 10


# ── waiting firings are dropped ──────────────────────────────────────────

def test_wanted_is_asked_before_each_queued_run_and_drop_clears_the_queue():
    workers, ran, marks = Workers(), [], []

    def wanted(b, mark):
        marks.append(mark)
        return mark != "dark"
    runner = tb.Runner(workers.start, lambda b, v: ran.append(v["n"]), wanted=wanted)
    b = binding()
    runner.fire(b, {"n": 1}, mark="lit")
    runner.fire(b, {"n": 2}, mark="dark")
    runner.fire(b, {"n": 3}, mark="lit")
    workers.run()
    assert ran == [1, 3] and marks == ["lit", "dark", "lit"]
    runner.fire(b, {"n": 4})
    runner.drop(b["id"])
    workers.run()
    assert ran == [1, 3]
    runner.fire(b, {"n": 5})
    runner.forget([])
    workers.run()
    assert ran == [1, 3]
