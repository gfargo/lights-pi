"""Effects, tap tempo and the mic's beat clock keep time on a clock that a
change to the time of day can't move (the Pi has no RTC: NTP steps its clock
by hours some time after a cold boot)."""
import app as app_module
import beat_clock
import pytest


def test_a_wall_clock_step_does_not_move_the_tap_beat(monkeypatch):
    mono = [500.0]
    wall = [1_700_000_000.0]
    monkeypatch.setattr(app_module, "_fx_clock", lambda: mono[0])
    monkeypatch.setattr(app_module.time, "time", lambda: wall[0])
    monkeypatch.setattr(app_module, "_fx_tap_bpm", 120.0)
    clock = beat_clock.BeatClock(min_bpm=10, max_bpm=300)
    clock.align(500.0, 120.0, 500.0)                 # a beat now, every 0.5 s
    monkeypatch.setattr(app_module, "_fx_tap_clock", clock)

    mono[0] += 0.2
    wall[0] += 3 * 3600 + 0.2                         # NTP sets the clock forward three hours
    state = app_module._fx_tempo_state()
    # 0.2 s since the beat, whatever the time of day did; reported in server time.
    assert state["server_ms"] - state["last_beat_ms"] == 200
    assert state["server_ms"] == round(wall[0] * 1000)
    assert beat_clock.position_at(clock.snapshot(), app_module._fx_clock()) == pytest.approx(0.4)


def test_the_effects_clock_is_monotonic(monkeypatch):
    before = app_module._fx_clock()
    monkeypatch.setattr(app_module.time, "time", lambda: 0.0)    # the time of day jumps back to 1970
    assert app_module._fx_clock() >= before


def test_mic_start_and_stop_run_off_the_hub(monkeypatch):
    """Both wait for the capture thread (seconds, if a device is slow to
    close): on the hub that wait would stall every request."""
    off_hub = []
    monkeypatch.setattr(app_module, "_run_blocking", lambda fn, *a, **k: off_hub.append(fn.__name__) or fn(*a, **k))
    engine = type("E", (), {
        "start": lambda self, device=None, sensitivity=None: True,
        "stop": lambda self: None,
        "subscribe": lambda self, cb: None, "unsubscribe": lambda self, cb: None,
        "get_state": lambda self: {"enabled": False, "sensitivity": 0.01, "device": None},
    })()
    monkeypatch.setattr(app_module, "_audio_engine", engine)
    monkeypatch.setattr(app_module, "_stop_audio_react", lambda *a, **k: None)
    assert app_module._audio_capture_on(device="hw:1,0") is True
    assert app_module.app.test_client().post("/api/audio/disable").status_code == 200
    assert off_hub == ["<lambda>", "<lambda>"]


def test_mic_start_and_stop_do_not_overlap(monkeypatch):
    """start() and stop() run in the thread pool, so two requests can
    overlap. A disable that arrives while a restart waits for the old
    capture thread must leave the mic off once both have returned."""
    import threading
    import time as _time

    from audio_engine import AudioEngine

    eng = AudioEngine()
    eng.available = True
    live = []

    def fake_loop(run):
        live.append(run)
        while True:
            with eng._lock:
                if not eng._running or eng._run != run:
                    break
            _time.sleep(0.01)
        _time.sleep(0.2)                 # a slow device close
        live.remove(run)

    monkeypatch.setattr(eng, "_capture_loop", fake_loop)
    assert eng.start()
    restart = threading.Thread(target=eng.start, kwargs={"sensitivity": 0.05})
    restart.start()
    _time.sleep(0.05)                    # the restart is inside its join
    eng.stop()                           # the disable, sent after the restart
    restart.join()
    _time.sleep(0.5)
    assert eng.get_state()["enabled"] is False
    assert live == []
