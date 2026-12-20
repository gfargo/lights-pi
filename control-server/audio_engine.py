"""Audio engine: USB mic → BPM + onset detection.

Onsets come from onset_detect.py (complex-domain onset detection in numpy,
set up to behave as aubio did) and the tempo from beat_clock.py's tracker.

Designed to import cleanly even when numpy/sounddevice are absent — all
hardware-gated code lives inside the capture thread and is guarded by the
`available` flag.  Pure helpers at module level are unit-testable with no
hardware dependency.
"""
import atexit
import os
import statistics
import sys
import threading
import time
from collections import deque

from audio_react import (
    BANDS,
    LevelTracker,
    ToneTracker,
    band_bins,
    band_energies_from_power,
    classify_hit,
    tone_from_centroid,
)
from beat_clock import BeatTracker, DownbeatGuess, bar_position, beat_from_taps, position_at

# ---------------------------------------------------------------------------
# Pure helpers — no hardware, fully unit-testable
# ---------------------------------------------------------------------------

def bpm_to_interval_ms(bpm: float) -> float:
    """Convert BPM to step interval in milliseconds."""
    if bpm <= 0:
        raise ValueError(f"BPM must be positive, got {bpm}")
    return 60_000.0 / bpm


def clamp_bpm(bpm: float, lo: float = 60.0, hi: float = 200.0) -> float:
    """Clamp detected BPM to a plausible musical range."""
    return max(lo, min(hi, float(bpm)))


def noise_gate_passes(rms: float, threshold: float) -> bool:
    """Return True when RMS energy exceeds the noise-gate threshold."""
    return threshold >= 0 and rms >= threshold


# Beat confidence (the tracker's autocorrelation peak) from which the beat
# counts as heard: effects follow the beat clock from there.
BEAT_LOCK_CONFIDENCE = 0.05


def smooth_bpm(history: list, window: int = 8) -> float:
    """Return a smoothed BPM estimate using a median of recent detections."""
    if not history:
        return 0.0
    recent = list(history[-window:]) if len(history) >= window else list(history)
    if not recent:
        return 0.0
    return float(statistics.median(recent))


# Rates tried in order. Many USB mics (wireless lapel dongles especially)
# only do 48 kHz; most others take 44.1 kHz.
CAPTURE_RATES = (44100, 48000)


def pick_samplerate(accepts, rates=CAPTURE_RATES):
    """First rate in ``rates`` that ``accepts(rate)`` allows, else None.

    ``accepts`` returns True/False or raises when the device refuses the rate.
    """
    for rate in rates:
        try:
            if accepts(rate) is not False:
                return rate
        except Exception:
            continue
    return None


# Saved mic settings (enabled, sensitivity, device, beat offset) survive a
# restart or a deploy; app.py keeps them in ~/.qlcplus/audio.json.
DEFAULT_SENSITIVITY = 0.02

# Beat offset: how far ahead of the mic's beat clock the lights render, to
# make up for the time from the sound to the light that the engine can't
# measure itself: the sound's trip to the mic, then the frame, QLC+, the DMX
# adapter, wireless DMX and the fixture on the way out. The sound card's own
# input delay is measured and taken off separately (input_latency_s).
DEFAULT_BEAT_OFFSET_MS = 50
BEAT_OFFSET_MIN_MS, BEAT_OFFSET_MAX_MS = -200, 400

# PortAudio's reported input latency is trusted up to this; above it (or
# missing, or not a number) the capture counts it as none.
MAX_INPUT_LATENCY_S = 0.5


def parse_beat_offset_ms(value) -> int | None:
    """A beat offset in whole milliseconds, or None when *value* isn't a
    number from BEAT_OFFSET_MIN_MS to BEAT_OFFSET_MAX_MS."""
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or not BEAT_OFFSET_MIN_MS <= num <= BEAT_OFFSET_MAX_MS:
        return None
    return int(round(num))


def input_latency_s(reported) -> float:
    """The sound card's input delay in seconds, from PortAudio's
    ``stream.latency``: how long before a read returns its newest sample was
    heard. 0 when it reports nothing usable."""
    if isinstance(reported, (tuple, list)):   # a duplex stream reports (in, out)
        reported = reported[0] if reported else None
    if isinstance(reported, bool):
        return 0.0
    try:
        lat = float(reported)
    except (TypeError, ValueError):
        return 0.0
    return lat if 0.0 <= lat <= MAX_INPUT_LATENCY_S else 0.0


def parse_audio_settings(raw, default_offset_ms: int = DEFAULT_BEAT_OFFSET_MS) -> dict:
    """Saved settings, checked: ``{"enabled", "sensitivity", "device",
    "beat_offset_ms", "lock_to_track"}``.

    Anything missing or malformed falls back to the default (mic off,
    sensitivity 0.02, the system default input, *default_offset_ms*, lock
    to track off)."""
    raw = raw if isinstance(raw, dict) else {}
    try:
        sens = float(raw.get("sensitivity", DEFAULT_SENSITIVITY))
    except (TypeError, ValueError):
        sens = DEFAULT_SENSITIVITY
    if not 0 <= sens <= 1 or sens != sens:   # also rejects NaN
        sens = DEFAULT_SENSITIVITY
    device = raw.get("device")
    if isinstance(device, bool) or not isinstance(device, (int, str)):
        device = None
    elif isinstance(device, str):
        device = device.strip() or None
    offset = parse_beat_offset_ms(raw.get("beat_offset_ms"))
    if offset is None:
        offset = parse_beat_offset_ms(default_offset_ms)
        offset = DEFAULT_BEAT_OFFSET_MS if offset is None else offset
    return {"enabled": raw.get("enabled") is True, "sensitivity": sens, "device": device,
            "beat_offset_ms": offset, "lock_to_track": raw.get("lock_to_track") is True}


MAX_TAP_AGE_S = 20.0    # taps older than this aren't the music playing now


def parse_beat_taps(ago_ms) -> tuple[list | None, str | None]:
    """(taps' ages in seconds, oldest first, or None; error). *ago_ms* is
    how long before the request each tap was, from the browser."""
    if not isinstance(ago_ms, list) or not ago_ms:
        return None, "send the taps: {\"ago_ms\": [1500, 1000, 500, 0]}"
    ages = []
    for a in ago_ms:
        if isinstance(a, bool) or not isinstance(a, (int, float)) or a != a \
                or not 0 <= a <= MAX_TAP_AGE_S * 1000:
            return None, f"each tap's ago_ms is a number from 0 to {int(MAX_TAP_AGE_S * 1000)}"
        ages.append(a / 1000.0)
    return sorted(ages, reverse=True), None


def device_label(device) -> str:
    """How the UI names a device setting."""
    return "the default input" if device is None else f"input {device!r}"


def input_device_present(device, devices) -> bool:
    """Whether *device* (None, an index or a name) is among *devices*, the
    list ``sounddevice.query_devices()`` returns, as an input.

    None means the system default, so any input will do. A name matches
    the way sounddevice matches it: case-insensitive substring of the
    device name (e.g. ``"hw:1,0"`` or ``"USB"``)."""
    inputs = [(i, d) for i, d in enumerate(devices or [])
              if isinstance(d, dict) and (d.get("max_input_channels") or 0) > 0]
    if device is None:
        return bool(inputs)
    if isinstance(device, int):
        return any(i == device for i, _ in inputs)
    needle = str(device).lower()
    return any(needle in str(d.get("name", "")).lower() for _, d in inputs)


def sound_cards_fingerprint(cards_path: str = "/proc/asound/cards",
                            dev_dir: str = "/dev/snd", platform: str | None = None):
    """A cheap reading of which sound cards Linux has: the text of
    /proc/asound/cards and the names in /dev/snd. It changes when a USB mic
    is plugged in or out. None off Linux, or when neither can be read."""
    if (platform or sys.platform) != "linux":
        return None
    try:
        with open(cards_path, encoding="utf-8", errors="replace") as f:
            cards = f.read()
    except OSError:
        cards = None
    try:
        nodes = tuple(sorted(os.listdir(dev_dir)))
    except OSError:
        nodes = None
    if cards is None and nodes is None:
        return None
    return cards, nodes


class RescanGate:
    """Whether the missing-mic watcher re-scans PortAudio on this look.

    A re-scan (``sd._terminate()`` + ``sd._initialize()``) re-opens every
    ALSA device, which is slow on a Pi and fills the journal with ALSA's
    messages, so the watcher (one look every DEVICE_WATCH_INTERVAL_S) doesn't
    re-scan on every look:

    - With a *fingerprint* (``sound_cards_fingerprint``, on Linux) it
      re-scans on the first look, when the fingerprint changes and for
      *settle* looks after a change (the device node or its permissions
      can lag the card by a moment), and otherwise once every *max_gap*
      looks, in case a device came free without a card changing.
    - Without one (another system, or nothing readable) it backs off: the
      gaps between re-scans double from one look to *max_gap* looks.
    """

    _UNSET = object()

    def __init__(self, fingerprint=sound_cards_fingerprint, max_gap: int = 12, settle: int = 2):
        self._fingerprint = fingerprint
        self.max_gap = max(1, int(max_gap))
        self.settle = max(0, int(settle))
        self._last = self._UNSET   # the fingerprint at the last look
        self._settle_left = 0
        self._since = 0            # looks since the last re-scan
        self._wait = 1             # backoff: looks from one re-scan to the next

    def due(self) -> bool:
        """Called once per look; True when this look should re-scan."""
        try:
            fp = self._fingerprint()
        except Exception:
            fp = None
        self._since += 1
        last, self._last = self._last, fp
        if fp is None:
            # Back off: re-scan on looks 1, 3, 7, 15, then every max_gap.
            if self._since >= self._wait:
                self._wait = min(self.max_gap, self._wait * 2)
                return self._rescan()
            return False
        if fp != last:
            # Re-scan; after a real change (not the first reading) the next
            # few looks too.
            self._settle_left = 0 if last is self._UNSET or last is None else self.settle
            return self._rescan()
        if self._settle_left > 0:
            self._settle_left -= 1
            return self._rescan()
        return self._rescan() if self._since >= self.max_gap else False

    def _rescan(self) -> bool:
        self._since = 0
        return True


# ---------------------------------------------------------------------------
# AudioEngine
# ---------------------------------------------------------------------------

TREBLE_HZ = (6000.0, 16000.0)


class TrebleHits:
    """Sharp rises in the treble: hi-hats, shakers, the top of a clap. Pure.

    Fed the treble's spectral flux (how much the 6–16 kHz spectrum rose since
    the last spectrum) and the bass's, about 43 times a second. A hit is
    flux well above its last second (``k`` standard deviations), more than
    the bass rose (a kick's click isn't a hat), and at least ``min_gap_s``
    after the last one. Scored on recorded songs, about three in four land
    on a 16th note of the beat (half would by chance); in a room, about two
    in three.
    """

    def __init__(self, k: float = 2.5, floor: float = 0.01, window: int = 43,
                 warmup: int = 10, min_gap_s: float = 0.07):
        self.k, self.floor, self.warmup, self.min_gap_s = k, floor, warmup, min_gap_s
        self._hist: deque = deque(maxlen=window)
        self._last = -1e9

    def reset(self) -> None:
        self._hist.clear()

    def update(self, flux: float, low_flux: float, t: float) -> bool:
        hist = self._hist
        hist.append(flux)
        n = len(hist)
        if n < self.warmup:
            return False
        mean = sum(hist) / n
        sd = (sum((x - mean) ** 2 for x in hist) / n) ** 0.5
        if flux > mean + self.k * sd and flux > self.floor and low_flux < flux and t - self._last > self.min_gap_s:
            self._last = t
            return True
        return False


class AudioEngine:
    """Captures audio from a USB mic and publishes BPM + onset events.

    Usage::

        engine = AudioEngine()
        if engine.available:
            engine.subscribe(lambda evt: print(evt))
            engine.start()
            ...
            engine.stop()

    Subscribers are callables that receive one dict argument:
        {"type": "bpm",    "bpm": 120.0}
        {"type": "onset",  "onset_ms": 1700000000000, "rms": 0.042, "kind": "kick"}
        {"type": "level",  "level": 0.63}            (about 10 per second)

    Beat phase: a ``BeatTracker`` (beat_clock.py) follows where the beats
    fall, not just the tempo. Readers take ``beat_snapshot()`` and turn it
    into a beat position with ``beat_clock.position_at``, so effects pulse
    on the music's beats instead of from whenever they started.

    Threading. Capture is a blocking PortAudio read every ~12 ms, so it must
    run on a real OS thread: as a green thread under gunicorn's eventlet
    worker it would never yield and would starve every HTTP request (the
    #109 failure). app.py calls ``use_threading()`` with eventlet's original
    threading module and ``set_dispatch()`` with a function that hands each
    subscriber call to the hub, so subscribers never run on the capture
    thread there. Readers on other OS threads (the QLC+ loop) use the
    lock-free ``*_snapshot()`` methods.
    """

    def __init__(self):
        self._threading = threading
        self._lock = threading.Lock()
        # PortAudio re-scans (terminate + initialize) close every open
        # stream. Held across a re-scan and the stream open that follows it,
        # so the device watcher can't re-scan under a mic that's starting.
        self._pa_lock = threading.Lock()
        # Held across a whole start() or stop(). Both wait for the capture
        # thread, and app.py runs them in the thread pool, so two requests
        # (a double click, two clients) can overlap: without this, a disable
        # could finish inside a restart's wait and the mic would stay on, or
        # two restarts could each start a capture thread.
        self._life_lock = threading.Lock()
        self._subscribers: list = []
        self._running = False
        self._thread: threading.Thread | None = None
        self._dispatch = lambda cb, event: cb(event)

        # Public state
        self._bpm: float = 0.0
        self._bpm_history: list[float] = []
        self._recent_rms: list[float] = []
        self._last_onset_ms: int = 0
        self._last_onset_kind: str = ""
        self._last_onset_strength: float = 0.0  # 0–1 loudness at the last hit
        self._level: float = 0.0          # 0–1 loudness, auto-gained
        self._sound: bool = False         # this hop got past the noise gate
        self._rms: float = 0.0            # this hop's raw RMS, not gained (0 when gated)
        self._treble_hit_ms: int | None = None   # time of day of the last treble hit
        self._tone: float = 0.5           # 0 bass-heavy … 1 bright, smoothed over seconds
        self._bar = (None, None)          # (offset 0–3, "marked" | "heard"): which beat is the one
        self._mark_one_at = None          # monotonic time of a "this is the one", for the capture thread
        self._bands: tuple = (0.0, 0.0, 0.0)  # 0–1 low/mid/high, each auto-gained
        self._sensitivity: float = DEFAULT_SENSITIVITY  # RMS noise-gate threshold
        self._device: str | int | None = None  # None = system default
        self._error: str | None = None  # last capture failure, shown in the UI
        # The mic was on before a restart but its device wasn't there.
        self._device_missing: bool = False
        self._on_capture_lost = None
        self._run = 0               # counts start() calls; see start()
        self._watch_thread = None   # waits for that device (watch_for_device)
        self._watch_pause = None    # its wait; set() ends it (shutdown)
        # What the watcher reads to tell whether a card came or went before
        # it re-scans PortAudio (RescanGate). Tests swap it.
        self._sound_fingerprint = sound_cards_fingerprint
        # Beat clock (beat_clock.py): a snapshot tuple replaced whole, and
        # how sure the tracker is of the beat (0–1).
        self._beat: tuple | None = None
        self._beat_confidence: float = 0.0
        # The open stream's input delay (input_latency_s), None until one
        # opens. Beats are stamped this much before each read returns.
        self._input_latency: float | None = None
        # Lock to track (a setting), and the running capture's tracker: other
        # threads only ask it for changes (BeatTracker.request_lock etc.).
        self._lock_to_track: bool = False
        self._tracker: BeatTracker | None = None

        # Availability is determined by lazy import at init time
        self.available: bool = self._check_deps()

    # ------------------------------------------------------------------
    # Dependency check
    # ------------------------------------------------------------------

    @staticmethod
    def _check_deps() -> bool:
        try:
            import numpy  # noqa: F401
            import sounddevice  # noqa: F401
            return True
        except (ImportError, OSError):
            # sounddevice raises OSError when PortAudio native lib is absent
            return False

    # ------------------------------------------------------------------
    # Runtime wiring (see the class docstring)
    # ------------------------------------------------------------------

    def use_threading(self, module) -> None:
        """Run capture on *module*'s threads and locks (call before start)."""
        self._threading = module
        self._lock = module.Lock()
        self._pa_lock = module.Lock()
        self._life_lock = module.Lock()

    def set_on_capture_lost(self, callback) -> None:
        """*callback()* runs on the capture thread when a running stream
        fails (see _capture_ended). app.py hands it to the hub."""
        self._on_capture_lost = callback

    def set_dispatch(self, dispatch) -> None:
        """*dispatch(callback, event)* delivers one event to one subscriber."""
        self._dispatch = dispatch

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def start(self, device=None, sensitivity: float | None = None) -> bool:
        """Start audio capture. Returns False if deps unavailable."""
        if not self.available:
            return False
        with self._life_lock:
            return self._start(device, sensitivity)

    def _start(self, device, sensitivity) -> bool:
        with self._lock:
            if sensitivity is not None:
                self._sensitivity = float(sensitivity)
            if device is not None:
                self._device = device
            if self._running:
                # Restart: signal existing thread to stop, wait briefly
                self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)
        with self._lock:
            # A new run. A thread from the run before that outlived the join
            # above (a slow device close) sees the number change: it stops
            # reading and leaves this run's state alone when it ends.
            self._run += 1
            self._running = True
            self._error = None
            self._device_missing = False
            self._bpm = 0.0
            self._bpm_history = []
            self._recent_rms = []
            self._level = 0.0
            self._sound = False
            self._rms = 0.0
            self._bands = (0.0, 0.0, 0.0)
            self._beat = None
            self._beat_confidence = 0.0
            self._thread = self._threading.Thread(
                target=self._capture_loop,
                args=(self._run,),
                daemon=True,
                name="audio-engine",
            )
            self._thread.start()
        return True

    def stop(self):
        """Stop audio capture and join the capture thread. Also ends a wait
        for a missing device: the mic was turned off on purpose."""
        with self._life_lock:
            self._stop()

    def _stop(self) -> None:
        with self._lock:
            self._running = False
            if self._device_missing:
                self._device_missing = False
                self._error = None
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)

    def shutdown(self) -> None:
        """Stop capture and the device watcher before the process exits.

        Registered with atexit for the module's engine, after sounddevice is
        imported, so it runs first (atexit is last in, first out). Without
        it, sounddevice's own exit handler terminates PortAudio under a
        capture thread that is still reading: the read fails ("Invalid
        stream pointer", "File descriptor in bad state") and native code can
        touch freed memory, which crashed the worker on its way out
        (SIGSEGV, or SIGABRT from malloc_consolidate)."""
        if self._watch_pause is not None:
            self._watch_pause.set()
        try:
            self.stop()
        except Exception as exc:   # exiting anyway: say why, don't raise
            print(f"[audio-engine] shutdown failed: {exc}")
        if self._watch_thread is not None and self._watch_thread.is_alive():
            self._watch_thread.join(timeout=3)

    def get_state(self) -> dict:
        """Thread-safe snapshot of current engine state."""
        with self._lock:
            return {
                "available": self.available,
                "enabled": self._running,
                "bpm": round(self._bpm, 1),
                "last_onset_ms": self._last_onset_ms,
                "last_onset_kind": self._last_onset_kind,
                "level": round(self._level, 3),
                "bands": dict(zip(BANDS, (round(b, 3) for b in self._bands), strict=True)),
                "beat": {
                    "locked": self._beat is not None and self._beat_confidence >= BEAT_LOCK_CONFIDENCE,
                    "confidence": round(self._beat_confidence, 3),
                    **self._beat_follow_state(),
                },
                "lock_to_track": self._lock_to_track,
                "sensitivity": self._sensitivity,
                "device": self._device,
                "error": self._error,
                "device_missing": self._device_missing,
                "input_latency_ms": (None if self._input_latency is None
                                     else round(self._input_latency * 1000, 1)),
            }

    def configure(self, device=None, sensitivity: float | None = None,
                  lock_to_track: bool | None = None) -> None:
        """Set the device, noise gate and lock to track without starting
        capture (used to restore saved settings at startup)."""
        with self._lock:
            self._device = device
            if sensitivity is not None:
                self._sensitivity = float(sensitivity)
            if lock_to_track is not None:
                self._lock_to_track = bool(lock_to_track)

    def mark_device_missing(self, message: str) -> None:
        """The saved device isn't plugged in: the UI shows *message*."""
        with self._lock:
            self._device_missing = True
            self._error = message

    # How often watch_for_device looks for the missing mic, and the longest
    # it goes without re-scanning PortAudio (see RescanGate).
    DEVICE_WATCH_INTERVAL_S = 5.0
    DEVICE_WATCH_MAX_GAP_S = 60.0

    def device_watch_tick(self, rescan_due=None) -> str:
        """One look for the missing device; starts capture when it's there.
        Returns "started", "wait" (not there yet), or "done" when there's
        nothing to wait for any more (enabled or disabled meanwhile).
        *rescan_due()*, when given, says whether this look re-scans and
        lists the devices; when it says no, the look is "wait"."""
        if not self._device_missing or self._running:
            return "done"
        if rescan_due is not None and not rescan_due():
            return "wait"
        devices = self.list_devices()
        if devices is None or not input_device_present(self._device, devices):
            return "wait"
        return "started" if self.start() else "done"

    def watch_for_device(self, on_started=None, interval: float | None = None) -> None:
        """After mark_device_missing: look for the device every few seconds
        on a real OS thread (PortAudio calls block) and start capture once
        it's plugged in. *on_started()* runs after that, from the watcher
        thread (app.py hands it to the hub). One watcher at a time.

        A look re-scans PortAudio only when RescanGate says so: on Linux
        when the sound cards changed (so a mic is found on the next look
        after it's plugged in) and at least once a minute; elsewhere every
        look at first, backing off to once a minute."""
        if self._watch_thread is not None and self._watch_thread.is_alive():
            return
        interval = self.DEVICE_WATCH_INTERVAL_S if interval is None else interval
        gate = RescanGate(self._sound_fingerprint,
                          max_gap=max(1, round(self.DEVICE_WATCH_MAX_GAP_S / max(interval, 1e-3))))
        # A native Event's wait: time.sleep is a green sleep under eventlet.
        pause = self._threading.Event()
        self._watch_pause = pause

        def loop():
            while not pause.wait(interval):
                try:
                    result = self.device_watch_tick(gate.due)
                except Exception as exc:
                    print(f"[audio-engine] device watch failed: {exc}")
                    continue
                if result == "wait":
                    continue
                if result == "started":
                    print("[audio-engine] the mic was plugged in; capture started")
                    if on_started is not None:
                        try:
                            on_started()
                        except Exception as exc:
                            print(f"[audio-engine] device watch callback failed: {exc}")
                return

        self._watch_thread = self._threading.Thread(target=loop, daemon=True, name="audio-device-watch")
        self._watch_thread.start()

    def list_devices(self):
        """sounddevice's device list after a re-scan, or None when it can't
        be read (no sounddevice, PortAudio failure)."""
        if not self.available:
            return None
        try:
            import sounddevice as sd
            with self._pa_lock:
                # A re-scan would cut a running stream. Checked under the
                # lock: a capture thread that's starting has set _running
                # before it takes the lock to open its stream.
                if not self._running:
                    try:
                        sd._terminate()
                        sd._initialize()
                    except Exception:
                        pass
                return [dict(d) for d in sd.query_devices()]
        except Exception as exc:
            print(f"[audio-engine] device list failed: {exc}")
            return None

    def get_bpm(self) -> float:
        """Return the current smoothed BPM (0.0 if no signal)."""
        with self._lock:
            return self._bpm

    def bpm_snapshot(self) -> float:
        """Lock-free read of the current BPM, safe from any OS thread.

        Reading a float attribute is atomic under the GIL. Use this from the
        QLC+ loop thread, where taking self._lock (a green lock under
        eventlet) can wedge the loop.
        """
        return self._bpm

    def onset_snapshot(self) -> tuple:
        """Lock-free (last_onset_ms, kind) for the QLC+ loop thread."""
        return self._last_onset_ms, self._last_onset_kind

    def hit_strength_snapshot(self) -> float:
        """Lock-free 0–1 strength of the last hit: the auto-gained loudness
        when it fired, so a big hit reads near 1 and a soft one lower."""
        return self._last_onset_strength

    def beat_snapshot(self) -> tuple:
        """Lock-free (clock snapshot or None, confidence 0–1) for the QLC+
        loop thread. Pass the snapshot to ``beat_clock.position_at``.
        (None, 0.0) while the mic is off."""
        if not self._running:
            return None, 0.0
        return self._beat, self._beat_confidence

    def level_snapshot(self) -> float:
        """Lock-free 0–1 loudness for the QLC+ loop thread."""
        return self._level

    def treble_hit_snapshot(self) -> int | None:
        """Lock-free: when the last treble hit (TrebleHits) was heard, in ms
        of the time of day like onsets, or None."""
        return self._treble_hit_ms

    def rms_snapshot(self) -> float:
        """Lock-free raw RMS of the latest audio, not auto-gained: 0 under
        the noise gate. For loudness over minutes, where the gained level
        would drift back to the middle."""
        return self._rms

    def running_snapshot(self) -> bool:
        """Lock-free: whether capture is running."""
        return bool(self._running)

    def tone_snapshot(self) -> float:
        """Lock-free 0 (bass-heavy) to 1 (bright) tone of the music, smoothed
        over a few seconds. Holds its last value through quiet."""
        return self._tone

    def sound_snapshot(self) -> bool:
        """Lock-free: whether the latest audio got past the noise gate.
        False while the mic is off."""
        return self._sound

    def bands_snapshot(self) -> dict:
        """Lock-free ``{"low", "mid", "high"}`` 0–1 levels for the QLC+ loop thread.

        The tuple is replaced whole on each update, so a reader never sees a
        half-written set.
        """
        return dict(zip(BANDS, self._bands, strict=True))

    def _beat_follow_state(self) -> dict:
        """How the beat is being followed: the tracker's state ("listening",
        "following", "locked", "resyncing"), whether it is held on taps, and
        why it last re-synced. "off" while the mic is off."""
        tr = self._tracker if self._running else None
        if tr is None:
            return {"state": "off", "held": False, "last_resync": None}
        return {"state": tr.state, "held": tr.held, "last_resync": tr.last_resync}

    def set_lock_to_track(self, on: bool) -> None:
        """Lock to track on or off: saved with the settings, and applied to
        the running capture at its next hop."""
        with self._lock:
            self._lock_to_track = bool(on)
            tr = self._tracker
        if tr is not None:
            tr.request_lock(bool(on))

    def resync_beat(self) -> bool:
        """Find the beat again from what the mic hears, letting go of a
        lock or of tapped beats. False while the mic is off."""
        tr = self._tracker if self._running else None
        if tr is None:
            return False
        tr.resync()
        return True

    def mark_one(self, ago_s: float = 0.0, now: float | None = None) -> bool:
        """The beat nearest *ago_s* seconds before *now* is the one: bars
        count from it until the song changes. False while there's no beat."""
        if self._tracker is None or not self._running or self._beat is None:
            return False
        now = time.monotonic() if now is None else now
        self._mark_one_at = now - max(0.0, ago_s)    # the capture thread applies it
        return True

    def _bar_now(self) -> dict | None:
        """Where the beat is now in its bar and phrase, for the Audio tab."""
        snap = self._beat
        if snap is None or self._beat_confidence <= 0:
            return None
        offset, source = self._bar
        where = bar_position(position_at(snap, time.monotonic()), offset)
        return {**where, "source": source} if where else None

    def bar_snapshot(self) -> tuple:
        """Lock-free (offset 0–3 or None, "marked" | "heard" | None): which
        beat of the bar is the one, as an offset into the beat clock's count."""
        return self._bar

    def tap_beat(self, ages: list, now: float | None = None) -> tuple[bool, str | None]:
        """Put the beat on a person's taps, *ages* seconds before *now*
        (oldest first), and hold it there. (ok, why not)."""
        tr = self._tracker if self._running else None
        if tr is None:
            return False, "Turn the mic on first: the taps line up the beat it hears."
        now = time.monotonic() if now is None else now
        heard = tr.bpm if tr.confidence >= tr.min_confidence else None
        fit = beat_from_taps([now - a for a in ages], heard)
        if fit is None:
            return False, "Tap at least 4 times, evenly, on the beat you want."
        tr.anchor(*fit)
        return True, None

    def set_sensitivity(self, value: float) -> None:
        """Change the noise gate while running."""
        with self._lock:
            self._sensitivity = float(value)

    def calibrate(self) -> dict:
        """Auto-set noise gate from recent ambient audio samples.

        Requires the engine to be running so samples are available.
        Sets sensitivity to 3× the measured background RMS floor.
        """
        with self._lock:
            recent = list(self._recent_rms[:30])  # oldest 30 frames = ~350ms
        if not recent:
            return {
                "success": False,
                "error": "No audio samples yet — enable the audio engine first",
            }
        floor = statistics.mean(recent)
        threshold = floor * 3.0
        with self._lock:
            self._sensitivity = threshold
        return {
            "success": True,
            "noise_floor_rms": round(floor, 6),
            "threshold": round(threshold, 6),
        }

    def subscribe(self, cb) -> None:
        with self._lock:
            if cb not in self._subscribers:
                self._subscribers.append(cb)

    def unsubscribe(self, cb) -> None:
        with self._lock:
            self._subscribers = [s for s in self._subscribers if s is not cb]

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _notify(self, event: dict) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        for cb in subscribers:
            try:
                self._dispatch(cb, event)
            except Exception as exc:
                print(f"[audio-engine] subscriber error: {exc}")

    def _capture_ended(self, error: str | None, streamed: bool, run: int | None = None) -> None:
        """Capture stopped. The readings go back to silence either way, so an
        effect still drawing from the *_snapshot() methods fades to its quiet
        look instead of holding the last loud frame. A stream that failed
        after audio had been arriving (the mic unplugged, an ALSA error) is
        treated like a missing device: on_capture_lost() lets the app start
        watch_for_device, which restarts capture when the mic is back. A
        stream that never opened is left off, so a bad setting isn't retried
        for ever."""
        with self._lock:
            if run is not None and run != self._run:
                return      # an earlier run's thread: a newer one owns the state
            lost = error is not None and streamed and self._running
            self._running = False
            self._level = 0.0
            self._sound = False
            self._rms = 0.0
            self._bands = (0.0, 0.0, 0.0)
            self._bpm = 0.0
            self._beat = None
            self._beat_confidence = 0.0
            if error is not None:
                self._error = error
            if lost:
                self._device_missing = True
                self._error = (f"The mic stopped ({error}). It starts again by itself "
                               "once it's back, or press Enable.")
            callback = self._on_capture_lost if lost else None
        if callback is not None:
            try:
                callback()
            except Exception as exc:
                print(f"[audio-engine] capture-lost callback failed: {exc}")

    def _capture_loop(self, run: int | None = None) -> None:
        """Background capture thread: read audio → detect BPM + onset → notify.
        *run* is the start() this thread belongs to (None: the current one)."""
        if run is None:
            run = self._run
        error = None
        streamed = False   # audio was arriving before any failure
        try:
            import numpy as np
            import sounddevice as sd
            from onset_detect import OnsetDetector

            def _accepts(rate):
                sd.check_input_settings(device=self._device, channels=1,
                                        samplerate=rate, dtype="float32")
                return True

            hop = 512
            buf = 1024
            # Re-scan through stream open under the PortAudio lock (see
            # __init__); the stream starts below, outside it.
            with self._pa_lock:
                # PortAudio lists devices once, when it starts. Re-scan so a
                # mic plugged in after the server started is found.
                try:
                    sd._terminate()
                    sd._initialize()
                except Exception as exc:
                    print(f"[audio-engine] device re-scan failed: {exc}")
                sr = pick_samplerate(_accepts)
                if sr is None:
                    raise RuntimeError(
                        "the input device accepts none of "
                        + ", ".join(f"{r} Hz" for r in CAPTURE_RATES))
                stream = sd.InputStream(
                    device=self._device,
                    channels=1,
                    samplerate=sr,
                    blocksize=hop,
                    dtype="float32",
                )
            in_latency = input_latency_s(getattr(stream, "latency", None))
            self._input_latency = in_latency
            print(f"[audio-engine] capturing at {sr} Hz, input latency {in_latency * 1000:.1f} ms")
            try:   # the stream is open: close it if setup fails
                onset_det = OnsetDetector(buf, hop, sr)

                # Hit classification looks at the last 2048 samples (~46 ms,
                # ~21 Hz bins) so the kick band has enough resolution.
                fft_size = 2048
                window = np.hanning(fft_size).astype("float32")
                ring = np.zeros(fft_size, dtype="float32")
                tracker = LevelTracker()
                # Per-band loudness: each band gains itself, so a bass-heavy mix
                # still moves the high band. Faster release than overall loudness
                # so the bands pulse.
                bins = band_bins(sr, fft_size)
                band_trackers = [LevelTracker(attack=0.6, release=0.15) for _ in BANDS]
                band_scale = fft_size / 4   # Hann-windowed rfft magnitude → ~signal amplitude
                # Tone (colour from the sound): the spectral centroid of
                # 30 Hz–8 kHz, smoothed over seconds, each spectrum.
                freqs = np.fft.rfftfreq(fft_size, 1.0 / sr)
                tone_a, tone_b = int(np.searchsorted(freqs, 30.0)), int(np.searchsorted(freqs, 8000.0))
                tone_freqs = freqs[tone_a:tone_b]
                tone_tracker = ToneTracker(2 * hop / sr, start=self._tone)
                # Beat phase from the onset curve (the onset detector's value
                # plus the low band's flux, computed with the band levels every
                # other hop).
                beat_tracker = BeatTracker(hop / sr, lock=self._lock_to_track)
                self._tracker = beat_tracker
                low_a, low_b = bins["low"]
                prev_low = None
                low_flux = 0.0
                treble_a, treble_b = (int(np.searchsorted(freqs, hz)) for hz in TREBLE_HZ)
                prev_treble = None
                treble_hits = TrebleHits()
                hop_count = 0
                downbeat = DownbeatGuess()
                seen_resyncs = 0
                quiet_hops = 0
                forget_after = max(1, round(2.0 * sr / hop))     # 2 s of quiet: a new song
                self._bar = (None, None)
                self._mark_one_at = None
                last_level_emit = 0.0
                last_bpm_emitted = -1.0
                last_bpm_emit = 0.0
            except BaseException:
                stream.close()
                raise

            with stream:   # starts it; closes it when capture ends
                while self._running and self._run == run:
                    data, _ = stream.read(hop)
                    streamed = True
                    # Monotonic, not the time of day: the beat clock must not
                    # jump when NTP sets the Pi's clock (app.py: _fx_clock).
                    # Less the sound card's input delay: the newest sample was
                    # heard that long before the read returned.
                    read_at = time.monotonic() - in_latency
                    samples = data[:, 0]
                    rms = float(np.sqrt(np.mean(samples ** 2)))
                    ring = np.concatenate((ring[hop:], samples))

                    # Loudness for the amplitude effect (plain float write:
                    # readers on other threads take no lock).
                    self._level = tracker.update(rms, self._sensitivity)
                    gate_open = noise_gate_passes(rms, self._sensitivity)
                    self._sound = gate_open
                    self._rms = rms if gate_open else 0.0

                    # Band levels for the spectrum effect, every other hop
                    # (~43 a second, more than the ~33 fps renderer needs).
                    hop_count += 1
                    # This hop's rfft magnitudes, once computed: a hit in the
                    # same hop classifies from them instead of a second FFT.
                    spectrum = None
                    if hop_count % 2 == 0:
                        if gate_open:
                            spectrum = np.abs(np.fft.rfft(ring * window))
                            amps = [float(np.sqrt(np.sum(spectrum[a:b] ** 2))) / band_scale
                                    for a, b in bins.values()]
                            cur_low = np.log1p(100.0 * spectrum[low_a:low_b] / band_scale)
                            low_flux = (float(np.mean(np.maximum(0.0, cur_low - prev_low)))
                                        if prev_low is not None else 0.0)
                            prev_low = cur_low
                            cur_treble = np.log1p(100.0 * spectrum[treble_a:treble_b] / band_scale)
                            if prev_treble is not None and treble_hits.update(
                                    float(np.mean(np.maximum(0.0, cur_treble - prev_treble))), low_flux, read_at):
                                self._treble_hit_ms = int(time.time() * 1000)
                            prev_treble = cur_treble
                            power = spectrum[tone_a:tone_b] ** 2
                            total = float(np.sum(power))
                            if total > 0:
                                centroid = float(np.dot(power, tone_freqs)) / total
                                self._tone = tone_tracker.update(tone_from_centroid(centroid))
                        else:
                            amps = [0.0, 0.0, 0.0]
                            prev_low, low_flux = None, 0.0
                            prev_treble = None
                        self._bands = tuple(t.update(a) for t, a in zip(band_trackers, amps, strict=True))

                    now = time.monotonic()
                    if now - last_level_emit >= 0.1:
                        last_level_emit = now
                        self._notify({
                            "type": "level",
                            "level": round(self._level, 3),
                            "bands": [round(b, 3) for b in self._bands],
                            "tone": round(self._tone, 3),
                            "bar": self._bar_now(),
                            "beat": {"state": beat_tracker.state, "held": beat_tracker.held,
                                     "last_resync": beat_tracker.last_resync},
                        })

                    # Rolling RMS history for calibration
                    with self._lock:
                        self._recent_rms.append(rms)
                        if len(self._recent_rms) > 200:
                            self._recent_rms = self._recent_rms[-200:]

                    # Always feed the detector to keep its phase history
                    is_onset, odf = onset_det(samples)

                    # Beat phase: feed the tracker every hop (silence too, so
                    # its confidence falls and the clock coasts).
                    beat_tracker.feed(odf if gate_open else 0.0,
                                      low_flux if gate_open else 0.0, read_at)
                    # Its best tempo guess, heard as a steady beat or not.
                    raw_bpm = beat_tracker.estimate
                    self._beat = beat_tracker.clock.snapshot()
                    self._beat_confidence = beat_tracker.confidence
                    # Bars: a new song (a re-sync, or 2 s of quiet) forgets
                    # which beat was the one.
                    quiet_hops = 0 if gate_open else quiet_hops + 1
                    if beat_tracker.resyncs != seen_resyncs or quiet_hops == forget_after:
                        seen_resyncs = beat_tracker.resyncs
                        downbeat.reset()
                    mark_at = self._mark_one_at
                    if mark_at is not None:
                        self._mark_one_at = None
                        downbeat.mark(position_at(self._beat, mark_at) if self._beat else None)
                    self._bar = downbeat.offset()
                    beat_locked = beat_tracker.locked

                    # Update BPM estimate when gate is open and tempo has a
                    # reading. With the beat heard, the readout is the beat
                    # clock's tempo, the one effects follow.
                    if gate_open and raw_bpm > 0:
                        clamped = clamp_bpm(raw_bpm)
                        with self._lock:
                            self._bpm_history.append(clamped)
                            if len(self._bpm_history) > 32:
                                self._bpm_history = self._bpm_history[-32:]
                            self._bpm = (clamp_bpm(beat_tracker.clock.bpm) if beat_locked
                                         else smooth_bpm(self._bpm_history))
                        # Only tell the UI when the readout would change, at
                        # most twice a second (this branch runs ~86 times/s).
                        if abs(self._bpm - last_bpm_emitted) >= 0.5 and now - last_bpm_emit >= 0.5:
                            last_bpm_emitted, last_bpm_emit = self._bpm, now
                            self._notify({"type": "bpm", "bpm": round(self._bpm, 1)})

                    # Fire onset only when above noise gate
                    if gate_open and is_onset:
                        onset_ms = int(time.time() * 1000)
                        if spectrum is None:
                            spectrum = np.abs(np.fft.rfft(ring * window))
                        kind = classify_hit(*band_energies_from_power(spectrum * spectrum, bins))
                        # Kind and strength first, then the timestamp
                        # readers key on.
                        self._last_onset_strength = round(max(0.0, min(1.0, self._level)), 3)
                        self._last_onset_kind = kind
                        self._last_onset_ms = onset_ms
                        if beat_tracker.confidence >= beat_tracker.min_confidence and self._beat:
                            downbeat.add_hit(position_at(self._beat, read_at), kind,
                                             self._last_onset_strength)
                        self._notify({
                            "type": "onset",
                            "onset_ms": onset_ms,
                            "rms": round(rms, 4),
                            "kind": kind,
                            "strength": self._last_onset_strength,
                        })

        except Exception as exc:
            print(f"[audio-engine] capture error: {exc}")
            error = str(exc)
        finally:
            self._capture_ended(error, streamed, run)


# Module-level singleton — imported and used by app.py
_engine = AudioEngine()


def _shutdown_at_exit() -> None:
    _engine.shutdown()


# After AudioEngine() imported sounddevice, so this runs before its exit
# handler terminates PortAudio (see AudioEngine.shutdown).
atexit.register(_shutdown_at_exit)
