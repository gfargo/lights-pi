"""cue_transport.py: the cue list clock and what to fire on a jump."""
import cue_transport as ct
import pytest

CUES = [
    {"at_ms": 0, "action": "activate_scene"},
    {"at_ms": 10_000, "action": "strobe"},
    {"at_ms": 20_000, "action": "strobe"},
    {"at_ms": 30_000, "action": "activate_scene"},
    {"at_ms": 40_000, "action": "fade"},
]


def test_clock_runs_pauses_resumes_and_seeks():
    c = ct.new_clock(1000, now=100.0)
    assert ct.position(c, 102.5) == 3500
    p = ct.pause(c, 102.5)
    assert p["paused"] and ct.position(p, 200.0) == 3500
    assert ct.pause(p, 300.0) is p                       # pausing twice changes nothing
    r = ct.resume(p, 200.0)
    assert ct.position(r, 201.0) == 4500 and r["gen"] == c["gen"] + 1
    s = ct.seek(r, 150_000, 201.0)
    assert ct.position(s, 201.0) == 150_000 and not s["paused"] and s["gen"] == r["gen"] + 1
    assert ct.seek(p, 5, 1.0)["paused"]                  # keeps paused
    t = ct.retime(p, 9000, 5.0)
    assert not t["paused"] and t["gen"] == p["gen"]      # drift fix: no replay


@pytest.mark.parametrize("pos,expected", [
    (0, [0]),                       # the top: just the first cue
    (5_000, [0]),
    (15_000, [0, 1]),               # the scene, then the strobe that came after it
    (25_000, [0, 1, 2]),
    (30_000, [3]),                  # a cue exactly at the point is part of the look
    (45_000, [3, 4]),
])
def test_replay_starts_at_the_last_base_cue(pos, expected):
    assert ct.replay_indexes(CUES, pos) == expected


def test_replay_without_a_base_cue_and_its_cap():
    mods = [{"at_ms": i * 10, "action": "strobe"} for i in range(30)]
    assert ct.replay_indexes(mods, 5) == [0]
    assert len(ct.replay_indexes(mods, 10_000)) == ct.MAX_REPLAY
    assert ct.replay_indexes(CUES[1:], 500) == []


def test_next_and_due():
    assert ct.next_index(CUES, 0) == 1
    assert ct.next_index(CUES, 9_999) == 1
    assert ct.next_index(CUES, 10_000) == 2
    assert ct.next_index(CUES, 99_000) == 5
    assert ct.due_indexes(CUES, 1, 25_000) == [1, 2]
    assert ct.due_indexes(CUES, 3, 25_000) == []


def test_sleep_for():
    assert ct.sleep_for(CUES, 1, 9_990, 0.05) == pytest.approx(0.01)
    assert ct.sleep_for(CUES, 1, 0, 0.05) == 0.05
    assert ct.sleep_for(CUES, 5, 0, 0.05) == 0.05


@pytest.mark.parametrize("raw,expected", [(1.5, 1.5), ("2", 2.0), (-1, None), ("x", None), (True, None), (float("nan"), None)])
def test_parse_seconds(raw, expected):
    assert ct.parse_seconds(raw) == expected
