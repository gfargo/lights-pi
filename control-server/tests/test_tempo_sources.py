"""Which clock drives the shared tempo (tempo_sources.py): the order, the
fallback and what a source may answer."""
import math

import pytest
import tempo_sources as ts
from beat_clock import position_at


class Fake:
    """A clock source that can be switched off."""

    def __init__(self, sid, bpm, start=0.0):
        self.id, self.bpm, self.start, self.on = sid, bpm, start, True
        self.now = 0.0

    def snapshot(self):
        if not self.on:
            return None
        period = 60 / self.bpm
        return {"bpm": self.bpm, "confidence": 1.0,
                "beat_at": self.start + math.floor((self.now - self.start) / period) * period}


class Rig:
    def __init__(self, **bpms):
        self.fakes = {sid: Fake(sid, bpm) for sid, bpm in bpms.items()}
        self.shared = ts.SharedTempo(lambda: [ts.ClockSource(f.id, f.id.upper(), f.snapshot)
                                              for f in self.fakes.values()])
        self.now = 1000.0
        self.changes = []

    def set_order(self, *order):
        self._time(self.now)
        change = self.shared.configure(list(order) or None, self.now)
        self.changes += [change] if change else []

    def _time(self, now):
        self.now = now
        for f in self.fakes.values():
            f.now = now

    def run(self, seconds):
        for _ in range(round(seconds / 0.25)):
            self._time(self.now + 0.25)
            change = self.shared.tick(self.now)
            self.changes += [change] if change else []
        return self.shared.selector.driving


def test_no_order_is_off():
    rig = Rig(midi=128, mic=100)
    assert rig.shared.following() is None and rig.run(2) is None and rig.shared.clock.snapshot() is None


def test_the_first_that_is_there_drives():
    rig = Rig(midi=128, mic=100)
    rig.fakes["midi"].on = False
    rig.set_order("midi", "mic")
    assert rig.changes == [{"from": None, "to": "mic", "reason": "order"}]
    assert rig.shared.following().bpm == pytest.approx(100)


def test_falls_back_and_comes_back():
    rig = Rig(midi=128, mic=100, fixed=90)
    rig.set_order("midi", "mic", "fixed")
    assert rig.run(3) == "midi" and rig.shared.clock.bpm == pytest.approx(128)
    rig.fakes["midi"].on = False
    assert rig.run(1.25) == "midi"                    # a moment away isn't gone
    assert rig.shared.clock.bpm == pytest.approx(128)
    assert rig.run(0.75) == "mic"
    assert rig.changes[-1] == {"from": "midi", "to": "mic", "reason": "dropped"}
    rig.fakes["mic"].on = False
    assert rig.run(2) == "fixed"
    rig.fakes["midi"].on = True
    assert rig.run(1.5) == "fixed"                    # it has to stay for a while first
    assert rig.run(1) == "midi"
    assert rig.changes[-1] == {"from": "fixed", "to": "midi", "reason": "back"}


def test_one_that_comes_and_goes_doesnt_take_over():
    rig = Rig(midi=128, mic=100)
    rig.fakes["midi"].on = False
    rig.set_order("midi", "mic")
    for _ in range(10):
        rig.fakes["midi"].on = True
        rig.run(1)
        rig.fakes["midi"].on = False
        assert rig.run(0.5) == "mic"


def test_nobody_left_carries_on_at_the_last_tempo():
    rig = Rig(midi=128)
    rig.set_order("midi")
    rig.run(1)
    before = position_at(rig.shared.clock.snapshot(), rig.now)
    rig.fakes["midi"].on = False
    assert rig.run(10) is None
    assert rig.changes[-1] == {"from": "midi", "to": None, "reason": "dropped"}
    assert rig.shared.clock.bpm == pytest.approx(128)
    assert position_at(rig.shared.clock.snapshot(), rig.now) - before == pytest.approx(10 * 128 / 60, abs=0.05)
    rig.fakes["midi"].on = True
    rig.run(0.25)
    assert rig.changes[-1] == {"from": None, "to": "midi", "reason": "first"}


def test_a_new_order_counts_at_once():
    rig = Rig(midi=128, mic=100)
    rig.set_order("midi", "mic")
    rig.run(3)
    rig.set_order("mic", "midi")
    assert rig.changes[-1] == {"from": "midi", "to": "mic", "reason": "order"}
    rig.set_order("midi")                             # the one driving is taken out
    assert rig.shared.selector.driving == "midi"


def test_off_and_on_again_starts_without_the_old_tempo():
    rig = Rig(midi=128)
    rig.set_order("midi")
    rig.set_order()
    assert rig.shared.following() is None
    rig.fakes["midi"].on = False
    rig.set_order("midi")
    assert rig.shared.following().snapshot() is None


def test_the_position_never_jumps_or_runs_back():
    """From one source to another, half a beat apart and at another tempo."""
    rig = Rig(midi=128, mic=97)
    rig.fakes["mic"].start = 0.31
    rig.set_order("midi", "mic")
    rig.run(3)
    rig.fakes["midi"].on = False
    last = position_at(rig.shared.clock.snapshot(), rig.now)
    for _ in range(40):
        rig.run(0.25)
        pos = position_at(rig.shared.clock.snapshot(), rig.now)
        assert 0 < pos - last < 0.25 * 128 / 60 * 1.6
        last = pos
    mic = rig.fakes["mic"].snapshot()
    off = position_at(rig.shared.clock.snapshot(), mic["beat_at"])
    assert abs(off - round(off)) < 0.02               # and ends up on the mic's beat


def test_a_broken_source_is_reported_and_passed_over():
    def broken():
        raise RuntimeError("no players")
    shared = ts.SharedTempo(lambda: [ts.ClockSource("x.dj", "DJ", broken, "x"),
                                     ts.ClockSource("fixed", "Fixed", Fake("fixed", 90).snapshot)])
    shared.configure(["x.dj", "gone", "fixed"], 0.0)
    assert shared.selector.driving == "fixed"
    rows = {r["id"]: r for r in shared.describe(0.0)}
    assert rows["x.dj"]["problem"] == "RuntimeError: no players" and not rows["x.dj"]["present"]
    assert rows["gone"]["installed"] is False and rows["fixed"]["driving"]


@pytest.mark.parametrize("raw,problem", [
    (None, None),
    ({"bpm": 0, "beat_at": 0, "confidence": 0}, None),      # not there, and nothing wrong
    ((120, 5.0, 1), "dict"),
    ({"bpm": 120, "confidence": 1}, "numbers"),
    ({"bpm": float("nan"), "beat_at": 5.0, "confidence": 1}, "numbers"),
    ({"bpm": True, "beat_at": 5.0, "confidence": 1}, "numbers"),
    ({"bpm": 900, "beat_at": 5.0, "confidence": 1}, "900 BPM"),
    ({"bpm": 120, "beat_at": 1.7e9, "confidence": 1}, "monotonic"),
])
def test_answers_that_dont_count(raw, problem):
    reading, why = ts.read(raw, 6.0)
    assert reading is None
    assert (why is None) if problem is None else problem in why


def test_settings():
    default = {"order": None, "midi_port": None, "fixed_bpm": 120.0}
    for raw in (None, [], {"order": "tap", "midi_port": 3, "fixed_bpm": "x"}, {"order": [], "fixed_bpm": 9999}):
        assert ts.parse_settings(raw) == default
    saved = ts.parse_settings({"order": ["x.gone", "tap"], "midi_port": "IAC", "fixed_bpm": 90})
    known = ["tap", "fixed"]
    assert ts.update_settings(saved, {"order": ["tap", "x.gone"]}, known)[0]["order"] == ["tap", "x.gone"]
    assert ts.update_settings(saved, {"order": None}, known)[0] == {**saved, "order": None}
    for body, why in (({}, "send"), ([], "send"), ({"order": ["nope"]}, "nope"), ({"order": []}, "list"),
                      ({"order": ["tap", "tap"]}, "twice"), ({"order": [1]}, "list"), ({"midi_port": 5}, "midi_port"),
                      ({"midi_port": " "}, "midi_port"), ({"fixed_bpm": 5}, "fixed_bpm"),
                      ({"fixed_bpm": True}, "fixed_bpm")):
        assert why in ts.update_settings(saved, body, known)[1]
