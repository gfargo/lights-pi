"""Mic settings survive a restart: saved by the /api/audio routes, put back
by _restore_audio_settings at startup."""
import json
import sys
import threading
import time
import types
from pathlib import Path

import app
import pytest
from audio_engine import (
    DEFAULT_SENSITIVITY,
    AudioEngine,
    device_label,
    input_device_present,
    parse_audio_settings,
)

USB_MIC = {"name": "USB Composite Device: Audio (hw:1,0)", "max_input_channels": 1}
HDMI = {"name": "vc4-hdmi-0: MAI PCM i2s-hifi-0 (hw:0,0)", "max_input_channels": 0}


class TestParseAudioSettings:
    def test_defaults_for_nothing(self):
        assert parse_audio_settings(None) == {"enabled": False, "sensitivity": DEFAULT_SENSITIVITY, "device": None}

    def test_keeps_good_values(self):
        raw = {"enabled": True, "sensitivity": 0.01, "device": "hw:1,0"}
        assert parse_audio_settings(raw) == raw

    def test_int_device(self):
        assert parse_audio_settings({"device": 2})["device"] == 2

    @pytest.mark.parametrize("sens", ["loud", -0.1, 1.5, float("nan"), None])
    def test_bad_sensitivity_falls_back(self, sens):
        assert parse_audio_settings({"sensitivity": sens})["sensitivity"] == DEFAULT_SENSITIVITY

    @pytest.mark.parametrize("device", [True, [1], {"a": 1}, "  "])
    def test_bad_device_is_default(self, device):
        assert parse_audio_settings({"device": device})["device"] is None

    def test_enabled_must_be_true(self):
        assert parse_audio_settings({"enabled": "yes"})["enabled"] is False


class TestInputDevicePresent:
    def test_default_needs_any_input(self):
        assert input_device_present(None, [HDMI, USB_MIC])
        assert not input_device_present(None, [HDMI])
        assert not input_device_present(None, [])

    def test_by_index(self):
        assert input_device_present(1, [HDMI, USB_MIC])
        assert not input_device_present(0, [HDMI, USB_MIC])   # output only
        assert not input_device_present(5, [HDMI, USB_MIC])

    def test_by_name_substring(self):
        assert input_device_present("hw:1,0", [HDMI, USB_MIC])
        assert input_device_present("usb composite", [HDMI, USB_MIC])
        assert not input_device_present("hw:2,0", [HDMI, USB_MIC])

    def test_label(self):
        assert device_label(None) == "the default input"
        assert device_label("hw:1,0") == "input 'hw:1,0'"


class TestEngineState:
    def test_configure_does_not_start(self):
        eng = AudioEngine()
        eng.configure(device="hw:1,0", sensitivity=0.01)
        state = eng.get_state()
        assert (state["enabled"], state["device"], state["sensitivity"]) == (False, "hw:1,0", 0.01)
        assert state["device_missing"] is False

    def test_mark_device_missing(self):
        eng = AudioEngine()
        eng.mark_device_missing("not plugged in")
        state = eng.get_state()
        assert state["device_missing"] is True
        assert state["error"] == "not plugged in"


def _fake_engine(devices=(USB_MIC,), available=True):
    calls = {"start": 0}
    eng = types.SimpleNamespace(
        available=available,
        state={"available": available, "enabled": False, "bpm": 0.0,
               "sensitivity": DEFAULT_SENSITIVITY, "device": None,
               "error": None, "device_missing": False},
    )
    eng.calls = calls
    eng.get_state = lambda: dict(eng.state)

    def start(device=None, sensitivity=None):
        calls["start"] += 1
        if device is not None:
            eng.state["device"] = device
        if sensitivity is not None:
            eng.state["sensitivity"] = sensitivity
        eng.state.update(enabled=True, error=None, device_missing=False)
        return True
    eng.start = start
    eng.stop = lambda: eng.state.update(enabled=False)
    eng.subscribe = eng.unsubscribe = lambda cb: None
    eng.set_sensitivity = lambda v: eng.state.update(sensitivity=v)
    eng.configure = lambda device=None, sensitivity=None: eng.state.update(device=device, sensitivity=sensitivity)
    eng.mark_device_missing = lambda msg: eng.state.update(device_missing=True, error=msg)
    eng.list_devices = lambda: list(devices) if devices is not None else None
    eng.watching = []
    eng.watch_for_device = lambda on_started=None, interval=None: eng.watching.append(on_started)
    return eng


@pytest.fixture
def engine(monkeypatch, tmp_path):
    eng = _fake_engine()
    monkeypatch.setattr(app, "_audio_engine", eng)
    monkeypatch.setattr(app, "AUDIO_SETTINGS_FILE", tmp_path / "audio.json")
    monkeypatch.setattr(app, "_stop_audio_react", lambda restore=True: None)
    return eng


def _saved():
    return json.loads(app.AUDIO_SETTINGS_FILE.read_text())


class TestRoutesSave:
    def test_enable_saves_on_with_sensitivity_and_device(self, engine):
        client = app.app.test_client()
        assert client.post("/api/audio/enable", json={"sensitivity": 0.01, "device": "hw:1,0"}).status_code == 200
        assert _saved() == {"enabled": True, "sensitivity": 0.01, "device": "hw:1,0"}

    def test_disable_saves_off_but_keeps_sensitivity(self, engine):
        client = app.app.test_client()
        client.post("/api/audio/enable", json={"sensitivity": 0.01})
        client.post("/api/audio/disable")
        assert _saved() == {"enabled": False, "sensitivity": 0.01, "device": None}

    def test_sensitivity_saved_while_running(self, engine):
        client = app.app.test_client()
        client.post("/api/audio/enable", json={})
        client.post("/api/audio/sensitivity", json={"sensitivity": 0.05})
        assert _saved() == {"enabled": True, "sensitivity": 0.05, "device": None}

    def test_sensitivity_saved_with_mic_off(self, engine):
        app.app.test_client().post("/api/audio/sensitivity", json={"sensitivity": 0.03})
        assert _saved() == {"enabled": False, "sensitivity": 0.03, "device": None}

    def test_failed_start_saves_nothing(self, engine):
        engine.start = lambda device=None, sensitivity=None: False
        resp = app.app.test_client().post("/api/audio/enable", json={})
        assert resp.status_code == 503
        assert not app.AUDIO_SETTINGS_FILE.exists()


class TestRestore:
    def _write(self, **data):
        app.AUDIO_SETTINGS_FILE.write_text(json.dumps(data))

    def test_nothing_saved_leaves_mic_off(self, engine):
        assert app._restore_audio_settings() == "off"
        assert engine.calls["start"] == 0
        assert engine.state["sensitivity"] == DEFAULT_SENSITIVITY

    def test_off_restores_sensitivity_only(self, engine):
        self._write(enabled=False, sensitivity=0.01, device="hw:1,0")
        assert app._restore_audio_settings() == "off"
        assert engine.calls["start"] == 0
        assert (engine.state["sensitivity"], engine.state["device"]) == (0.01, "hw:1,0")

    def test_on_with_device_present_starts(self, engine):
        self._write(enabled=True, sensitivity=0.01, device="hw:1,0")
        assert app._restore_audio_settings() == "on"
        assert engine.calls["start"] == 1
        assert engine.state["enabled"] and engine.state["sensitivity"] == 0.01

    def test_on_with_device_missing_does_not_start(self, engine, monkeypatch):
        monkeypatch.setattr(engine, "list_devices", lambda: [HDMI])
        self._write(enabled=True, sensitivity=0.01, device="hw:1,0")
        assert app._restore_audio_settings() == "device missing"
        assert engine.calls["start"] == 0
        assert len(engine.watching) == 1          # waits for it to be plugged in
        state = app.app.test_client().get("/api/audio").get_json()
        assert state["device_missing"] is True
        assert "hw:1,0" in state["error"]
        # Still saved as on, so the next restart with the mic in brings it back.
        assert _saved()["enabled"] is True

    def test_device_list_unreadable_still_tries(self, engine, monkeypatch):
        monkeypatch.setattr(engine, "list_devices", lambda: None)
        self._write(enabled=True)
        assert app._restore_audio_settings() == "on"

    def test_unavailable_engine(self, engine):
        engine.available = False
        self._write(enabled=True)
        assert app._restore_audio_settings() == "unavailable"
        assert engine.calls["start"] == 0

    def test_corrupt_file_is_ignored(self, engine):
        app.AUDIO_SETTINGS_FILE.write_text("{not json")
        assert app._restore_audio_settings() == "off"


class TestDeviceWatch:
    """The mic was on before a restart but unplugged: capture starts by
    itself once it's plugged in."""

    def _engine(self, monkeypatch, devices):
        eng = AudioEngine()
        eng.available = True
        eng.configure(device="hw:1,0", sensitivity=0.01)
        eng.mark_device_missing("not plugged in")
        monkeypatch.setattr(eng, "list_devices", lambda: devices())
        started = []

        def start(device=None, sensitivity=None):
            started.append(True)
            eng._running = True
            eng._device_missing = False
            return True
        monkeypatch.setattr(eng, "start", start)
        return eng, started

    def test_waits_until_plugged_in(self, monkeypatch):
        plugged = {"in": False}
        eng, started = self._engine(monkeypatch, lambda: [HDMI, USB_MIC] if plugged["in"] else [HDMI])
        assert eng.device_watch_tick() == "wait"
        assert started == []
        plugged["in"] = True
        assert eng.device_watch_tick() == "started"
        assert started == [True]

    def test_unreadable_device_list_keeps_waiting(self, monkeypatch):
        eng, started = self._engine(monkeypatch, lambda: None)
        assert eng.device_watch_tick() == "wait"
        assert started == []

    def test_done_once_enabled_by_hand(self, monkeypatch):
        eng, started = self._engine(monkeypatch, lambda: [USB_MIC])
        eng._running = True
        assert eng.device_watch_tick() == "done"
        assert started == []

    def test_disable_ends_the_wait(self, monkeypatch):
        eng, started = self._engine(monkeypatch, lambda: [USB_MIC])
        eng.stop()
        state = eng.get_state()
        assert state["device_missing"] is False and state["error"] is None
        assert eng.device_watch_tick() == "done"
        assert started == []

    def test_watcher_thread_starts_capture_and_reports(self, monkeypatch):
        plugged = {"in": False}
        eng, started = self._engine(monkeypatch, lambda: [USB_MIC] if plugged["in"] else [])
        reported = threading.Event()
        eng.watch_for_device(on_started=reported.set, interval=0.01)
        eng.watch_for_device(on_started=reported.set, interval=0.01)   # one watcher only
        assert not reported.wait(0.1)
        plugged["in"] = True
        assert reported.wait(2)
        eng._watch_thread.join(2)
        assert started == [True]
        assert not eng._watch_thread.is_alive()
        eng._running = False


class FakeSoundDevice(types.ModuleType):
    """Just enough of sounddevice to watch the PortAudio lock."""

    def __init__(self, engine):
        super().__init__("sounddevice")
        self.engine = engine
        self.events = []      # (call, lock held?)
        self.streams = []

    def _held(self):
        return self.engine._pa_lock.locked()

    def _terminate(self):
        self.events.append(("terminate", self._held()))

    def _initialize(self):
        self.events.append(("initialize", self._held()))

    def query_devices(self):
        self.events.append(("query", self._held()))
        return [USB_MIC]

    def check_input_settings(self, **kw):
        return None

    def InputStream(self, **kw):   # noqa: N802 (sounddevice's name)
        self.events.append(("open", self._held()))
        stream = types.SimpleNamespace(closed=False)
        stream.close = lambda: setattr(stream, "closed", True)
        self.streams.append(stream)
        return stream


class TestPortAudioLock:
    """A device re-scan closes every open PortAudio stream, so the watcher's
    re-scan and a starting mic's re-scan + stream open never overlap."""

    def test_list_devices_rescans_under_the_lock(self, monkeypatch):
        eng = AudioEngine()
        eng.available = True
        sd = FakeSoundDevice(eng)
        monkeypatch.setitem(sys.modules, "sounddevice", sd)
        assert eng.list_devices() == [USB_MIC]
        assert sd.events == [("terminate", True), ("initialize", True), ("query", True)]

    def test_no_rescan_once_the_mic_is_starting(self, monkeypatch):
        eng = AudioEngine()
        eng.available = True
        eng._running = True     # start() sets this before the capture thread runs
        sd = FakeSoundDevice(eng)
        monkeypatch.setitem(sys.modules, "sounddevice", sd)
        eng.list_devices()
        assert [e for e, _ in sd.events] == ["query"]
        eng._running = False

    def test_capture_opens_its_stream_under_the_lock(self, monkeypatch):
        eng = AudioEngine()
        sd = FakeSoundDevice(eng)
        import onset_detect

        def detector(*a):
            raise RuntimeError("stop here")
        monkeypatch.setattr(onset_detect, "OnsetDetector", detector)
        monkeypatch.setitem(sys.modules, "sounddevice", sd)
        eng._running = True
        eng._capture_loop()
        assert sd.events == [("terminate", True), ("initialize", True), ("open", True)]
        assert not eng._pa_lock.locked()
        assert sd.streams[0].closed          # setup failed: the open stream is closed
        assert eng.get_state()["error"] == "stop here"
        assert eng.get_state()["enabled"] is False

    def test_watcher_waits_for_a_starting_mic(self, monkeypatch):
        eng = AudioEngine()
        eng.available = True
        sd = FakeSoundDevice(eng)
        monkeypatch.setitem(sys.modules, "sounddevice", sd)
        eng._pa_lock.acquire()          # a capture thread mid re-scan/open
        done = threading.Event()
        threading.Thread(target=lambda: (eng.list_devices(), done.set()), daemon=True).start()
        assert not done.wait(0.1)       # blocked: no re-scan under it
        eng._running = True             # that capture thread's mic is on now
        eng._pa_lock.release()
        assert done.wait(2)
        assert [e for e, _ in sd.events] == ["query"]
        eng._running = False



class _FakeStream:
    """An open input stream: reads silence until closed, then fails the way
    PortAudio does when terminated under a read."""

    def __init__(self):
        self.closed = False
        self.read_once = threading.Event()

    def read(self, n):
        import numpy as np
        self.read_once.set()
        time.sleep(0.005)
        if self.closed:
            raise RuntimeError("Invalid stream pointer [PaErrorCode -9988]")
        return np.zeros((n, 1), dtype="float32"), False

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class TestHitSpectrum:
    """A hit on a hop that already took the spectrum for the band levels
    classifies from it rather than taking a second FFT."""

    def test_one_fft_per_hop_when_every_hop_is_a_hit(self, monkeypatch):
        np = pytest.importorskip("numpy")
        import onset_detect
        eng = AudioEngine()
        eng.available = True
        sd = FakeSoundDevice(eng)
        rng = np.random.default_rng(3)
        hops = 10

        class LoudStream(_FakeStream):
            reads = 0

            def read(self, n):
                LoudStream.reads += 1
                if LoudStream.reads >= hops:
                    eng._running = False      # this hop is the last
                return (0.3 * rng.standard_normal((n, 1))).astype("float32"), False

        sd.InputStream = lambda **kw: LoudStream()
        monkeypatch.setitem(sys.modules, "sounddevice", sd)
        monkeypatch.setattr(onset_detect, "OnsetDetector", lambda *a: (lambda samples: (True, 1.0)))
        ffts = []
        real_rfft = np.fft.rfft

        def counting_rfft(*args, **kwargs):
            ffts.append(1)
            return real_rfft(*args, **kwargs)
        monkeypatch.setattr(np.fft, "rfft", counting_rfft)
        kinds = []
        eng.subscribe(lambda evt: kinds.append(evt["kind"]) if evt["type"] == "onset" else None)
        eng._running = True
        eng._capture_loop()
        assert eng.get_state()["error"] is None
        assert len(kinds) == hops and set(kinds) <= {"kick", "snare", "other"}
        assert len(ffts) == hops      # was hops * 1.5: the band-level hops took two


class TestShutdown:
    """Before the process exits, capture stops and its stream closes, so
    sounddevice's exit handler never terminates PortAudio under a read (the
    "capture error" logged at every restart, and the worker's crash on exit)."""

    def test_capture_stops_and_closes_its_stream(self, monkeypatch):
        import onset_detect
        eng = AudioEngine()
        eng.available = True
        sd = FakeSoundDevice(eng)
        stream = _FakeStream()
        sd.InputStream = lambda **kw: stream
        monkeypatch.setitem(sys.modules, "sounddevice", sd)
        monkeypatch.setattr(onset_detect, "OnsetDetector", lambda *a: (lambda samples: (False, 0.0)))
        eng.start()
        assert stream.read_once.wait(2)
        eng.shutdown()
        assert not eng._thread.is_alive()
        assert stream.closed
        assert eng.get_state()["error"] is None        # stopped, not failed

    def test_ends_a_device_watch(self, monkeypatch):
        eng = AudioEngine()
        eng.available = True
        eng.configure(device="hw:1,0")
        eng.mark_device_missing("not plugged in")
        monkeypatch.setattr(eng, "list_devices", lambda: [])
        eng.watch_for_device(interval=30)
        assert eng._watch_thread.is_alive()
        started = time.monotonic()
        eng.shutdown()
        assert not eng._watch_thread.is_alive()
        assert time.monotonic() - started < 2

    def test_nothing_running_is_fine(self):
        eng = AudioEngine()
        eng.shutdown()
        assert eng.get_state()["enabled"] is False

    def test_module_engine_shuts_down_before_sounddevice(self):
        """atexit runs the last handler registered first. A fresh interpreter
        imports the module and checks the engine's handler runs before
        sounddevice's (when sounddevice is installed)."""
        import subprocess
        code = (
            "import atexit, sys\n"
            "calls = []\n"
            "try:\n"
            "    import sounddevice as sd\n"
            "except Exception:\n"
            "    print('skip'); sys.exit(0)\n"
            "orig = sd._exit_handler\n"
            "atexit.unregister(orig)\n"
            "atexit.register(lambda: print('sounddevice'))\n"
            "import audio_engine\n"
            "audio_engine._engine.shutdown = lambda: print('engine')\n"
        )
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             cwd=str(Path(app.__file__).parent), timeout=60)
        if out.stdout.strip() == "skip":
            pytest.skip("sounddevice is not installed")
        assert out.stdout.split() == ["engine", "sounddevice"], out.stderr


class TestCaptureEnded:
    def running(self):
        eng = AudioEngine()
        eng._running = True
        eng._level, eng._bands, eng._bpm = 0.8, (0.5, 0.4, 0.3), 120.0
        return eng

    def test_a_stream_that_fails_mid_capture_waits_for_the_mic(self):
        eng, lost = self.running(), []
        eng.set_on_capture_lost(lambda: lost.append(True))
        eng._capture_ended("device unavailable", streamed=True)
        state = eng.get_state()
        assert (state["enabled"], state["device_missing"]) == (False, True)
        assert "device unavailable" in state["error"]
        assert (state["level"], state["bpm"]) == (0.0, 0.0)   # effects go quiet, not frozen
        assert eng.bands_snapshot() == {"low": 0.0, "mid": 0.0, "high": 0.0}
        assert lost == [True]

    def test_a_stream_that_never_opened_is_not_retried(self):
        eng, lost = self.running(), []
        eng.set_on_capture_lost(lambda: lost.append(True))
        eng._capture_ended("bad sample rate", streamed=False)
        state = eng.get_state()
        assert (state["device_missing"], state["error"]) == (False, "bad sample rate")
        assert lost == []

    def test_an_error_while_stopping_is_not_a_lost_mic(self):
        eng, lost = self.running(), []
        eng.set_on_capture_lost(lambda: lost.append(True))
        eng._running = False            # stop() asked for it
        eng._capture_ended("stream closed", streamed=True)
        assert eng.get_state()["device_missing"] is False
        assert lost == []

    def test_a_normal_stop_clears_the_readings(self):
        eng = self.running()
        eng._capture_ended(None, streamed=True)
        state = eng.get_state()
        assert (state["enabled"], state["error"], state["level"]) == (False, None, 0.0)
