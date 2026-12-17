"""The MIDI clock parser (midi_clock.py): tempo, where the beats fall, and
what it makes of late, lost and missing ticks."""
import random

import pytest
from midi_clock import CONTINUE, SILENT_S, SONG_POSITION, START, STOP, TICK, MidiClock


class Sender:
    """A MIDI clock: sends ticks at a tempo, with the time each arrives."""

    def __init__(self, clock=None, t=100.0):
        self.clock = clock or MidiClock()
        self.t = t                          # when the next tick is due

    def send(self, *data, at=None):
        self.clock.message(list(data), self.t - 0.001 if at is None else at)

    def ticks(self, count, bpm, *, late=lambda i: 0.0, lose=()):
        step = 60.0 / bpm / 24
        for i in range(count):
            if i not in lose:
                self.clock.message([TICK], self.t + late(i))
            self.last = self.t
            self.t += step
        return self

    def read(self, after=0.001):
        return self.clock.snapshot(self.last + after)


def off_beat(reading, beat_at, bpm=None):
    """How far (in beats) a reading's beat is from the grid with a beat at
    *beat_at*, at the tempo sent (*bpm*) or the one read."""
    x = (reading["beat_at"] - beat_at) * (bpm or reading["bpm"]) / 60
    return abs(x - round(x))


@pytest.mark.parametrize("bpm", [10, 60, 93.7, 128, 174, 300])
def test_tempo_and_beat_from_start(bpm):
    s = Sender()
    s.send(START)
    first = s.t
    s.ticks(24 * 4 + 5, bpm)
    r = s.read()
    assert r["bpm"] == pytest.approx(bpm, rel=1e-4)
    assert off_beat(r, first) < 0.001
    assert r["confidence"] > 0.95 and s.clock.placed and s.clock.state(s.last) == "running"


def test_nothing_until_half_a_beat():
    s = Sender()
    assert s.clock.snapshot(100) is None and s.clock.state(100) == "waiting"
    s.send(START)
    s.ticks(12, 120)
    assert s.read() is None
    s.ticks(6, 120)
    assert s.read()["bpm"] == pytest.approx(120, rel=1e-4)


def test_the_beat_is_the_last_one_before_now():
    s = Sender()
    s.send(START)
    s.ticks(60, 120)
    now = s.last + 0.2
    assert 0 <= now - s.clock.snapshot(now)["beat_at"] < 0.5


def test_jitter_hardly_moves_it():
    """Up to 8 ms late at random: more than a third of a tick at 120."""
    rng = random.Random(3)
    s = Sender()
    s.send(START)
    first = s.t
    s.ticks(48, 120, late=lambda i: rng.uniform(0, 0.008))
    for _ in range(40):
        s.ticks(6, 120, late=lambda i: rng.uniform(0, 0.008))
        r = s.read(0.01)
        assert r["bpm"] == pytest.approx(120, rel=0.012)
        assert off_beat(r, first, 120) < 0.03


def test_a_stall_then_a_bunch_loses_nothing():
    """The callback waits 120 ms, then gets every tick at once."""
    s = Sender()
    s.send(START)
    first = s.t
    s.ticks(96, 120)
    step = 60 / 120 / 24
    s.ticks(6, 120, late=lambda i: (6 - i) * step)
    s.ticks(48, 120)
    r = s.read()
    assert r["bpm"] == pytest.approx(120, rel=0.01)
    assert off_beat(r, first, 120) < 0.01


@pytest.mark.parametrize("lose", [(5,), (5, 6), (0, 30, 60)])
def test_lost_ticks_dont_move_the_beat(lose):
    s = Sender()
    s.send(START)
    first = s.t
    s.ticks(96, 126)
    s.ticks(96, 126, lose=lose)
    r = s.read()
    assert r["bpm"] == pytest.approx(126, rel=0.002)
    assert off_beat(r, first) < 0.005


@pytest.mark.parametrize("new", [100, 140, 70])
def test_a_new_tempo_is_not_taken_for_lost_ticks(new):
    s = Sender()
    s.send(START)
    s.ticks(96, 120)
    beat = s.t                              # the next tick is a beat
    s.ticks(24 * 3, new)
    r = s.read()
    assert r["bpm"] == pytest.approx(new, rel=0.005)
    assert off_beat(r, beat) < 0.02


def test_a_slow_ride_is_followed():
    s = Sender()
    s.send(START)
    for i in range(80):
        s.ticks(6, 120 + i * 0.1)
    assert s.read()["bpm"] == pytest.approx(127.5, abs=0.6)


class TestTransport:
    def test_start_moves_the_beat(self):
        """Ticks run before Start, as many senders do: Start says which tick
        is the first beat."""
        s = Sender()
        s.ticks(37, 120)
        assert not s.clock.placed
        s.send(START)
        first = s.t
        s.ticks(1, 120)
        assert s.clock.placed and off_beat(s.read(), first) < 0.001    # at once, not a beat later
        s.ticks(50, 120)
        assert off_beat(s.read(), first) < 0.001

    def test_continue_carries_on_mid_beat(self):
        s = Sender()
        s.send(START)
        s.ticks(24 + 10, 120)               # stopped 10 ticks into beat two
        s.send(STOP)
        s.t += 3.0
        s.send(CONTINUE)
        start = s.t
        s.ticks(60, 120)
        assert off_beat(s.read(), start + 14 * 60 / 120 / 24) < 0.001

    def test_ticks_while_stopped_dont_move_the_song(self):
        s = Sender()
        s.send(START)
        s.ticks(24 + 10, 120)
        s.send(STOP)
        s.ticks(31, 120)
        s.send(STOP)                        # a second press changes nothing
        s.send(CONTINUE)
        start = s.t
        s.ticks(60, 120)
        assert off_beat(s.read(), start + 14 * 60 / 120 / 24) < 0.001

    def test_song_position_then_continue(self):
        """Position 6 sixteenths is a beat and a half in: the next beat comes
        half a beat after Continue."""
        s = Sender()
        s.send(START)
        s.ticks(50, 120)
        s.send(STOP)
        s.send(SONG_POSITION, 6, 0)
        s.send(CONTINUE)
        start = s.t
        s.ticks(60, 120)
        assert off_beat(s.read(), start + 0.25) < 0.001

    def test_song_position_is_14_bits_and_works_while_playing(self):
        s = Sender()
        s.send(START)
        s.ticks(50, 120)
        s.send(SONG_POSITION, 1, 1)         # 129 sixteenths: a sixteenth past a beat
        start = s.t
        s.ticks(60, 120)
        assert off_beat(s.read(), start + 3 * 0.125) < 0.001

    def test_stop_holds_the_tempo(self):
        s = Sender()
        s.send(START)
        first = s.t
        s.ticks(96, 124)
        s.send(STOP)
        r = s.clock.snapshot(s.last + 600)
        assert r["bpm"] == pytest.approx(124, rel=1e-3) and off_beat(r, first) < 0.01
        assert 0 < r["confidence"] <= 0.5 and s.clock.state(s.last + 600) == "stopped"

    def test_start_after_a_silence_is_on_the_beat_at_once(self):
        s = Sender()
        s.send(START)
        s.ticks(96, 124)
        s.send(STOP)
        s.t += 20.37
        s.send(START)
        first = s.t
        s.ticks(1, 124)
        assert off_beat(s.read(), first) < 0.001


class TestGone:
    def test_a_clock_that_vanishes_is_not_held(self):
        s = Sender()
        s.send(START)
        s.ticks(96, 120)
        assert s.clock.snapshot(s.last + SILENT_S - 0.05) is not None
        assert s.clock.snapshot(s.last + SILENT_S + 0.05) is None
        assert s.clock.state(s.last + 1) == "lost"

    def test_back_after_a_dropout_keeps_the_beat(self):
        s = Sender()
        s.send(START)
        first = s.t
        s.ticks(96, 120)
        s.ticks(24 * 5 + 7, 120, lose=range(24 * 5 + 7))     # 2.6 s of nothing
        s.ticks(1, 120)
        assert off_beat(s.read(), first) < 0.01
        s.ticks(48, 120)
        assert off_beat(s.read(), first) < 0.01 and s.clock.placed

    def test_back_after_a_long_time_starts_over(self):
        s = Sender()
        s.send(START)
        s.ticks(96, 120)
        s.t += 60.2
        first = s.t
        s.ticks(48, 120)
        assert off_beat(s.read(), first) < 0.001 and not s.clock.placed

    def test_reset_forgets(self):
        s = Sender()
        s.send(START)
        s.ticks(96, 120)
        s.clock.reset()
        assert s.clock.snapshot(s.last) is None and s.clock.state(s.last) == "waiting"


def test_short_and_other_messages_are_harmless():
    c = MidiClock()
    for data in ([SONG_POSITION], [SONG_POSITION, 1], [0xFE], [0xF6], [STOP], [CONTINUE]):
        c.message(data, 1.0)
    assert c.snapshot(1.0) is None


def test_every_tick_at_the_same_moment():
    c = MidiClock()
    for _ in range(100):
        c.message([TICK], 5.0)
    assert c.snapshot(5.0) is None
