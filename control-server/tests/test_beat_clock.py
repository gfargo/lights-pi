"""Tests for beat_clock: the phase-locked beat clock behind audio-speed effects."""
import math

import pytest
from beat_clock import BeatClock, BeatTracker, cycle_anchor, position_at, seconds_to_beat

HOP = 512 / 44100


def phase_err(clock, t):
    p = clock.position(t)
    return p - round(p)


class TestPositionAt:
    def test_none_without_tempo(self):
        assert position_at(None, 1.0) is None
        assert position_at((0.0, 0.0, None, 0.0), 1.0) is None

    def test_counts_beats(self):
        snap = (10.0, 4.0, 0.5, 0.0)
        assert position_at(snap, 10.0) == pytest.approx(4.0)
        assert position_at(snap, 11.0) == pytest.approx(6.0)

    def test_slew_spreads_over_one_beat(self):
        snap = (0.0, 0.0, 0.5, 0.2)
        assert position_at(snap, 0.25) == pytest.approx(0.5 + 0.1)
        assert position_at(snap, 0.5) == pytest.approx(1.2)
        assert position_at(snap, 1.0) == pytest.approx(2.2)   # used up after a beat

    def test_seconds_to_beat(self):
        snap = (0.0, 0.0, 0.5, 0.0)
        assert seconds_to_beat(snap, 0.1, 1.0) == pytest.approx(0.4)
        assert seconds_to_beat(snap, 0.6, 1.0) == 0.0
        assert seconds_to_beat(None, 0.0, 1.0) is None

    def test_cycle_anchor_is_the_beat_before(self):
        assert cycle_anchor(7.6, 1.0) == 7
        assert cycle_anchor(7.0, 4.0) == 7


class TestBeatClock:
    def test_starts_from_a_tempo_hint(self):
        c = BeatClock()
        assert c.snapshot() is None
        c.tempo_hint(120, now=5.0)
        assert c.bpm == pytest.approx(120)
        assert c.position(5.5) == pytest.approx(1.0)

    def test_locks_onto_the_beats(self):
        c = BeatClock()
        c.tempo_hint(120, now=0.0)
        # The music's beats fall 0.18 s (over a third of a beat) after the clock's.
        for k in range(40):
            t = 0.18 + 0.5 * k
            c.observe_beat(t, now=t + 0.01)
        assert abs(phase_err(c, 0.18 + 0.5 * 41)) < 0.03

    def test_follows_a_slightly_different_tempo(self):
        c = BeatClock()
        c.tempo_hint(120, now=0.0)
        period = 60 / 122.0
        for k in range(120):
            t = period * k
            c.observe_beat(t, now=t)
        assert c.bpm == pytest.approx(122, abs=0.6)
        assert abs(phase_err(c, period * 121)) < 0.05

    def test_position_never_runs_backwards(self):
        c = BeatClock()
        c.tempo_hint(120, now=0.0)
        last = c.position(0.0)
        t = 0.0
        for k in range(60):
            beat = 0.3 + 0.5 * k + (0.05 if k % 3 else -0.05)
            while t < beat:
                t += 0.01
                p = c.position(t)
                assert p >= last - 1e-9
                last = p
            c.observe_beat(beat, now=t)

    def test_moves_off_the_off_beat(self):
        c = BeatClock(flip_after=4)
        c.tempo_hint(120, now=0.0)
        for k in range(12):
            t = 0.25 + 0.5 * k          # exactly between the clock's beats
            c.observe_beat(t, now=t)
        assert abs(phase_err(c, 0.25 + 0.5 * 14)) < 0.1

    def test_re_seeds_after_a_lasting_tempo_change(self):
        c = BeatClock(hint_hold_s=2.0)
        c.tempo_hint(120, now=0.0)
        c.tempo_hint(90, now=1.0)
        assert c.bpm == pytest.approx(120)     # not yet: could be a blip
        c.tempo_hint(90, now=3.5)
        assert c.bpm == pytest.approx(90)

    def test_ignores_half_and_double_hints(self):
        c = BeatClock(hint_hold_s=0.0)
        c.tempo_hint(120, now=0.0)
        c.tempo_hint(60, now=1.0)
        c.tempo_hint(240, now=2.0)
        assert c.bpm == pytest.approx(120)

    def test_align_puts_a_beat_on_the_tap(self):
        c = BeatClock()
        c.align(10.0, 100, now=10.0)
        assert c.position(10.6) == pytest.approx(1.0)
        c.align(12.0, 100, now=12.0)          # a later tap, off the clock's grid
        assert abs(phase_err(c, 12.0 + 0.6 * 2)) < 1e-6

    def test_snapshot_matches_position(self):
        c = BeatClock()
        c.tempo_hint(128, now=0.0)
        c.observe_beat(0.1, now=0.2)
        assert position_at(c.snapshot(), 3.0) == pytest.approx(c.position(3.0))


def feed_clicks(tr, beats, dur, odf=1.0, low=0.0, off_beat_odf=0.0, start=0.0):
    """Onset curve: impulses on *beats* (and optional off-beats), per hop."""
    beats = sorted(beats)
    bi = 0
    i = int(start / HOP)
    while (i + 1) * HOP <= dur:
        t0, t1 = i * HOP, (i + 1) * HOP
        o = lo = 0.0
        while bi < len(beats) and beats[bi] < t1:
            if beats[bi] >= t0:
                o, lo = odf, low
            bi += 1
        if off_beat_odf:
            for b in beats:
                h = b + (beats[1] - beats[0]) / 2
                if t0 <= h < t1:
                    o = max(o, off_beat_odf)
        tr.feed(o, lo, t1)
        i += 1


class TestBeatTracker:
    def test_locks_to_a_click_track(self):
        tr = BeatTracker(HOP, delay_s=0.0)
        beats = [0.137 + 0.5 * k for k in range(60)]
        feed_clicks(tr, beats, 29.0)
        assert tr.locked
        assert tr.clock.bpm == pytest.approx(120, abs=1.5)
        errs = [abs(phase_err(tr.clock, b)) for b in beats[40:56]]
        assert max(errs) < 0.06

    def test_kick_wins_over_brighter_off_beats(self):
        # Hats on the off-beats are louder in the full band, but the kick is
        # in the low band too, so the beat goes on the kick.
        tr = BeatTracker(HOP, delay_s=0.0)
        beats = [0.05 + 60 / 100 * k for k in range(60)]
        feed_clicks(tr, beats, 30.0, odf=0.6, low=1.0, off_beat_odf=1.0)
        errs = [abs(phase_err(tr.clock, b)) for b in beats[35:48]]
        assert max(errs) < 0.08

    def test_follows_a_tempo_change(self):
        tr = BeatTracker(HOP, delay_s=0.0)
        a = [0.1 + 0.5 * k for k in range(40)]                  # 120 BPM to 20 s
        b = [a[-1] + 60 / 90 * (k + 1) for k in range(40)]      # then 90 BPM
        feed_clicks(tr, a + b, 46.0)
        assert tr.clock.bpm == pytest.approx(90, abs=2)
        late = [x for x in b if x > 38.0][:8]
        assert max(abs(phase_err(tr.clock, x)) for x in late) < 0.1

    def test_estimate_before_and_after_a_click_track(self):
        tr = BeatTracker(HOP, delay_s=0.0)
        assert tr.estimate == 0.0               # nothing heard yet
        feed_clicks(tr, [0.137 + 0.5 * k for k in range(30)], 8.0)
        assert tr.estimate == pytest.approx(120, abs=3)

    def test_estimate_is_kept_below_lock_confidence(self):
        # A guess too weak to lock still gives the BPM readout a value.
        tr = BeatTracker(HOP, delay_s=0.0, min_confidence=2.0)
        feed_clicks(tr, [0.137 + 0.5 * k for k in range(30)], 8.0)
        assert not tr.locked
        assert tr.estimate == pytest.approx(120, abs=3)

    def test_silence_coasts(self):
        tr = BeatTracker(HOP, delay_s=0.0)
        feed_clicks(tr, [0.1 + 0.5 * k for k in range(30)], 15.0)
        bpm = tr.clock.bpm
        for i in range(int(8 / HOP)):
            tr.feed(0.0, 0.0, 15.0 + (i + 1) * HOP)
        assert not tr.locked
        assert tr.clock.bpm == pytest.approx(bpm, abs=2)   # the tempo it had as the music stopped
        assert tr.clock.position(30.0) > tr.clock.position(23.0)

    def test_no_numpy_path_gives_the_same_tempo(self, monkeypatch):
        import beat_clock
        tr1 = BeatTracker(HOP, delay_s=0.0)
        feed_clicks(tr1, [0.1 + 0.5 * k for k in range(24)], 12.0)
        monkeypatch.setattr(beat_clock, "_np", None)
        tr2 = BeatTracker(HOP, delay_s=0.0)
        feed_clicks(tr2, [0.1 + 0.5 * k for k in range(24)], 12.0)
        assert math.isclose(tr1.bpm, tr2.bpm, rel_tol=1e-6)


class TestLockToTrack:
    """Lock to track (BeatTracker(lock=True)): hold a steady tempo, ride out
    a fill, and re-sync when the song changes."""

    def test_locks_after_a_steady_stretch(self):
        tr = BeatTracker(HOP, delay_s=0.0, lock=True)
        beats = [0.137 + 0.5 * k for k in range(60)]
        feed_clicks(tr, beats, 29.0)
        assert tr.state == "locked"
        errs = [abs(phase_err(tr.clock, b)) for b in beats[44:56]]
        assert max(errs) < 0.05

    def test_off_by_default(self):
        tr = BeatTracker(HOP, delay_s=0.0)
        feed_clicks(tr, [0.137 + 0.5 * k for k in range(60)], 29.0)
        assert tr.state == "following"

    def test_a_short_burst_of_off_beats_does_not_move_it(self):
        tr = BeatTracker(HOP, delay_s=0.0, lock=True)
        beats = [0.1 + 0.5 * k for k in range(80)]
        feed_clicks(tr, beats[:50], 25.0)
        assert tr.state == "locked"
        # Two seconds where only the off-beats sound (a fill), then the beat again.
        fill = [b + 0.25 for b in beats[50:54]]
        feed_clicks(tr, fill + beats[54:], 40.0, start=25.0)
        assert tr.state == "locked"
        assert max(abs(phase_err(tr.clock, b)) for b in beats[60:76]) < 0.06

    def test_re_syncs_after_a_gap_to_the_new_song(self):
        tr = BeatTracker(HOP, delay_s=0.0, lock=True)
        a = [0.1 + 0.5 * k for k in range(50)]                     # 120 BPM to 25 s
        feed_clicks(tr, a, 25.0)
        assert tr.state == "locked"
        for i in range(int(3.0 / HOP)):                            # 3 s of silence
            tr.feed(0.0, 0.0, 25.0 + (i + 1) * HOP)
        assert tr.state == "resyncing" and tr.last_resync == "gap"
        b = [28.33 + 60 / 100 * k for k in range(40)]             # 100 BPM, another phase
        feed_clicks(tr, b, 52.0, start=28.0)
        assert tr.resyncs >= 1
        assert tr.clock.bpm == pytest.approx(100, abs=2)
        assert max(abs(phase_err(tr.clock, x)) for x in [x for x in b if x > 44][:8]) < 0.08

    def test_re_syncs_when_the_tempo_changes_with_no_gap(self):
        tr = BeatTracker(HOP, delay_s=0.0, lock=True)
        a = [0.1 + 0.5 * k for k in range(50)]
        b = [a[-1] + 60 / 90 * (k + 1) for k in range(45)]       # straight into 90 BPM
        feed_clicks(tr, a + b, 55.0)
        assert tr.resyncs >= 1
        assert tr.clock.bpm == pytest.approx(90, abs=2)

    def test_resync_on_request(self):
        tr = BeatTracker(HOP, delay_s=0.0, lock=True)
        beats = [0.1 + 0.5 * k for k in range(60)]
        feed_clicks(tr, beats[:50], 25.0)
        tr.resync()
        feed_clicks(tr, beats[50:], 30.0, start=25.0)
        assert tr.resyncs == 1 and tr.last_resync == "asked"
        assert max(abs(phase_err(tr.clock, b)) for b in beats[54:60]) < 0.08

    def test_turning_it_off_goes_back_to_following(self):
        tr = BeatTracker(HOP, delay_s=0.0, lock=True)
        feed_clicks(tr, [0.1 + 0.5 * k for k in range(50)], 25.0)
        tr.set_lock(False)
        assert tr.state == "following"
