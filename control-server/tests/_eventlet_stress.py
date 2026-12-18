"""Stress the QLC+ loop bridge under a *real* eventlet.monkey_patch().

Run as a subprocess by test_eventlet_bridge_patched.py, because monkey-patching
can't be undone inside the pytest process. Imports the real app module (with
MOCK_DMX=1), drives one scenario, then prints a RESULT line and exits 0 if the
QLC+ loop is still alive, no greenlet ever tried to switch across OS threads,
and every worker greenlet finished.

usage: python _eventlet_stress.py <control-server dir> <scenario> [seconds]

scenarios:
  log    - the loop thread logs (via _call_on_hub) while hub greenlets log too.
           Logging straight from the loop thread wedged production in Nov 2026.
  emit   - the loop thread emits events while SSE subscribers wait on queues.
  calls  - many _qlc_run calls, some timing out, plus submit/cancel churn.
  wedge  - block the loop thread; _qlc_run's watchdog must replace the loop.
  stack  - cue stack GO / Back / jump / release, hand-set channels and blackout
           from hub greenlets while fades and follows run on the loop thread.
  fx     - effects started and stopped, scene look fades, cue stack GOs, hand-set
           channels and blackout from hub greenlets, while the effects runner
           and look fades run on the loop thread.
  decode - attach a 3-minute song to a cue list through the real route (#224):
           ffmpeg (or the stdlib WAV decoder when ffmpeg is missing) runs
           inside the request, and a ticker greenlet must keep getting the
           hub: the longest gap between its ticks must stay under 250 ms,
           and the bucketing must never run on the hub's own thread.
  strobe - strobes started, taken over and stopped, hand-set channels and
           blackouts from hub greenlets while dimmer-flash strobes (lights
           with no strobe channel) run on the loop thread.
  osc    - the OSC UDP listener started under the monkey-patch on a free port,
           then a burst of packets; every one must be handled. A listener on a
           non-green serve_forever loop starved the hub in Sep 2026 (#109):
           the port bound but nothing was ever accepted.
  desktop - the desktop host with a fake QLC+ child (fake_qlc.py): reloads
           through /loadProject, crashes and restarts, while the loop thread
           logs. The supervisor must bring QLC+ back, and the hub must stay
           responsive (gaps under 1 s) and stop must leave no child.
  events - extension on_event callbacks (one failing, one slow) while cue stack
           GOs run and the loop thread emits events. A good callback must get
           every event in order, only ever on the hub, see every cue fire, and
           get nothing after unload.
  preshow - DMX read-backs alone must never count as DMX output; then
           read-backs beside hand-set channel writes from hub greenlets; then
           whole pre-show checks two at a time, sharing one read-back, with
           snapshot and SD card checks in the thread pool (hub gaps < 500 ms).
  summary - the diagnostics summary's gatherer on a Pi host whose every
           command takes 100 ms (as journalctl and nmcli can on a Pi 3), for
           sixteen passes covering all three tiers, while requests for the
           summary keep coming. Every command must run off the hub's thread
           with the unpatched subprocess, no request may fail, and a ticker
           greenlet's longest gap must stay under 250 ms.
  bundle - three support bundles, each asked for twice at once, on a Pi host
           whose logs are long and slow to read, with the show and the chat
           included. One of each pair must get 429; every command and the
           redaction must run off the hub's thread, and a ticker greenlet's
           longest gap must stay under 250 ms.
  preview - LIGHTS_OUTPUT=preview against a WebSocket server that keeps
           dropping the connection, as a restarting QLC+ does: every new
           connection must get the unpatch commands first, while an Art-Net
           scan waits for replies without stalling the hub.
"""
import socketserver  # noqa: F401  (imported before the patch, as gunicorn does via logging.config)

import eventlet

eventlet.monkey_patch()

import asyncio  # noqa: E402
import io  # noqa: E402
import os  # noqa: E402
import queue  # noqa: E402
import random  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402

src, scenario = sys.argv[1], sys.argv[2]
seconds = float(sys.argv[3]) if len(sys.argv) > 3 else 3.0
os.environ["MOCK_DMX"] = "1"
sys.path.insert(0, src)
if scenario in ("preshow", "summary", "bundle", "flashlimit"):
    # Its own data folder: it saves snapshots and writes the SD card test file.
    import shutil  # noqa: E402
    import tempfile  # noqa: E402
    _data = tempfile.mkdtemp(prefix="lights-pi-stress-")
    shutil.copy(os.path.join(src, "tests", "fixtures", "sample.qxw"), os.path.join(_data, "default.qxw"))
    os.environ["LIGHTS_DATA_DIR"] = _data
    os.environ["QLC_WORKSPACE"] = os.path.join(_data, "default.qxw")

# The hub prints exceptions raised inside its timers to stderr; capture them.
captured = io.StringIO()
real_stderr = sys.stderr


class _Tee:
    def write(self, s):
        captured.write(s)
        real_stderr.write(s)

    def flush(self):
        real_stderr.flush()


sys.stderr = _Tee()

import app  # noqa: E402

assert app._eventlet_active(), "eventlet monkey patch not detected"
app._start_qlc_loop()

native_time = eventlet.patcher.original("time")
deadline = time.monotonic() + seconds
stats = {"ok": 0, "timeout": 0, "other": 0}


# A scenario added after the table at the bottom registers itself here, right
# after its own function, and describes itself in a comment above it. Two
# branches that each add one then never edit the same lines.
EXTRA_SCENARIOS = {}


def _loop_alive(timeout=3.0):
    return app._qlc_loop_responsive(timeout)


def _log_from_loop():
    async def body():
        while time.monotonic() < deadline:
            app._call_on_hub(app.log.info, "loop_side", n=1)
            await asyncio.sleep(0)
    app._qlc_submit(body())

    def hub_logger():
        while time.monotonic() < deadline:
            app.log.info("hub_side", n=1)
            eventlet.sleep(0)
    return [eventlet.spawn(hub_logger) for _ in range(5)]


def _emit_from_loop():
    def subscriber():
        q = app.EVENT_BUS.subscribe()
        while time.monotonic() < deadline:
            try:
                q.get(timeout=0.05)
            except queue.Empty:
                pass

    async def body():
        while time.monotonic() < deadline:
            app._emit("qlc_reconnect", {"url": "test"})
            await asyncio.sleep(0.001)
    workers = [eventlet.spawn(subscriber) for _ in range(5)]
    app._qlc_submit(body())
    return workers


def _calls():
    def caller():
        while time.monotonic() < deadline:
            delay = 0 if random.random() < 0.9 else 0.03
            try:
                app._qlc_run(asyncio.sleep(delay), timeout=0.02)
                stats["ok"] += 1
            except Exception as e:  # noqa: BLE001
                stats["timeout" if type(e).__name__ == "TimeoutError" else "other"] += 1

    def canceller():
        while time.monotonic() < deadline:
            h = app._qlc_submit(asyncio.sleep(random.uniform(0, 0.01)))
            eventlet.sleep(random.uniform(0, 0.01))
            h.cancel()
    return [eventlet.spawn(caller) for _ in range(20)] + [eventlet.spawn(canceller) for _ in range(5)]


def _wedge():
    old_loop = app._qlc_loop
    # Park the loop thread on a native sleep, standing in for a loop thread
    # stuck on a lock it will never get.
    old_loop.call_soon_threadsafe(native_time.sleep, 60)

    def caller():
        recovered_at = None
        while time.monotonic() < deadline + 10:
            try:
                app._qlc_run(asyncio.sleep(0), timeout=0.3)
                if app._qlc_loop is not old_loop:
                    recovered_at = time.monotonic()
                    break
            except Exception as e:  # noqa: BLE001
                stats["timeout" if type(e).__name__ == "TimeoutError" else "other"] += 1
        stats["ok"] += 1 if recovered_at else 0
    return [eventlet.spawn(caller)]


def _stack():
    import tempfile
    from pathlib import Path

    import cue_stack

    app.CUE_STACKS_FILE = Path(tempfile.mkdtemp()) / "cue_stacks.json"
    raw = [{"number": i + 1, "fade_ms": 40, "follow_ms": 0 if i % 3 == 0 else None,
            "look": {"values": {str(c): (i * 37 + c * 11) % 256 for c in range(1, 9)}}}
           for i in range(6)]
    cues, _ = cue_stack.normalize_cues(raw, app._parse_time_ms)
    app._save_cue_stacks({"next_id": 2, "stacks": [{"id": 1, "name": "Stress", "cues": cues}]})

    def operator():
        while time.monotonic() < deadline:
            roll = random.random()
            if roll < 0.6:
                _state, err, _code = app._cue_stack_go(1, "next")
                if err:
                    app._cue_stack_release()
            elif roll < 0.75:
                app._cue_stack_go(1, "back")
            elif roll < 0.9:
                app._cue_stack_go(1, "next", cue_ref=random.randint(1, 6))
            else:
                app._cue_stack_release()
            stats["ok"] += 1
            eventlet.sleep(random.uniform(0, 0.03))

    def hands():
        while time.monotonic() < deadline:
            if random.random() < 0.1:
                app._do_blackout(None)
            else:
                app.set_channel_values([(random.randint(1, 8), random.randint(0, 255))])
            eventlet.sleep(random.uniform(0, 0.05))
    return [eventlet.spawn(operator) for _ in range(3)] + [eventlet.spawn(hands)]


def _fx():
    import tempfile
    from pathlib import Path

    import effects as fx_mod

    tmp = Path(tempfile.mkdtemp())
    app.EFFECTS_FILE = tmp / "effects.json"
    app.STAGE_LAYOUT_FILE = tmp / "stage_layout.json"
    defs = []
    kinds = ("dimmer_wave", "dimmer_pulse", "rainbow", "two_color", "color_cycle", "color_cycle")
    for i, etype in enumerate(kinds):
        extra = {"colors": ["#0030ff", "#00a0a0", "#00ff40"], "spread": 1, "hold": 0.3,
                 "mode": "random" if i == 5 else "chase", "seed": 7,
                 "speed": {"mode": "time", "seconds": 0.5}} if etype == "color_cycle" else {}
        e, err = fx_mod.normalize({"name": f"FX {i}", "type": etype, "speed": {"bpm": 240}, "beats": 1, **extra})
        assert err is None, err
        defs.append({"id": i + 1, **e})
    app._save_effects({"effects": defs, "next_id": len(defs) + 1})
    workers = _stack()                       # cue stack fades fighting the effects

    def effector():
        while time.monotonic() < deadline:
            ref = random.randint(1, len(defs))
            try:
                if random.random() < 0.6:
                    app._fx_start(ref)
                else:
                    app._fx_stop(ref if random.random() < 0.8 else None)
            except app.EffectError:
                pass
            stats["ok"] += 1
            eventlet.sleep(random.uniform(0, 0.04))

    def fader():
        while time.monotonic() < deadline:
            look = [(c, random.randint(0, 255)) for c in range(1, 9)]
            app._look_fade(look, random.choice([0, 30, 80]))
            stats["ok"] += 1
            eventlet.sleep(random.uniform(0, 0.05))
    return workers + [eventlet.spawn(effector) for _ in range(2)] + [eventlet.spawn(fader)]


def _strobe():
    # Plain 3-channel pars and 7-channel Pro H-shaped pars by the name
    # heuristic: the pars have no strobe channel, so they flash their dimmer
    # or RGB on the loop thread while hub greenlets take strobes over, stop
    # them, hand-set channels and black out.
    rig = [{"id": i, "name": f"Par {i}", "manufacturer": "Stress", "model": "RGB" if i % 2 else "SlimPAR Pro H",
            "mode": "", "universe": 0, "address": i * 7, "channels": 3 if i % 2 else 7} for i in range(6)]
    app.get_workspace_fixtures = lambda root=None: [dict(f) for f in rig]
    app._target_fixtures = lambda groups=None: [dict(f) for f in rig if not groups or f["id"] % 2]

    def strober():
        while time.monotonic() < deadline:
            roll = random.random()
            if roll < 0.55:
                app.apply_strobe_live(random.choice([2, 6, 12, 20, "8Hz"]),
                                      random.choice([None, None, "80%"]),
                                      target_groups=random.choice([None, ["odd"]]))
            elif roll < 0.9:
                app.apply_strobe_live("off")
            else:
                app._do_blackout(pause_cue_lists=False)
            stats["ok"] += 1
            eventlet.sleep(random.uniform(0, 0.05))

    def hands():
        while time.monotonic() < deadline:
            app.set_channel_values([(c, random.randint(0, 255)) for c in range(1, 43)])
            stats["ok"] += 1
            eventlet.sleep(random.uniform(0, 0.03))
    return [eventlet.spawn(strober) for _ in range(2)] + [eventlet.spawn(hands)]


OSC_PACKETS = 20


# slowqlc: QLC+ answers every write 300 ms late while two timed cue lists
# fire, MIDI notes arrive on a native thread, OSC packets arrive and
# the loop thread defers calls to the hub (#412). A cue waiting on
# QLC+ must not hold up the rest: the loop's deferred calls run
# within 150 ms, MIDI is handled within 250 ms and in order, every
# list's cues fire in order, and a ticker greenlet's longest gap
# stays under 120 ms.
SLOW_QLC_S = 0.3
SLOWQLC_MAX_HUB_LAG_MS = 150
SLOWQLC_MAX_MIDI_LAG_MS = 250
SLOWQLC_MAX_GAP_MS = 120


def _slowqlc():
    """QLC+ answering slowly must only slow the work that waits on it (#412)."""
    import socket

    import osc_backend
    from pythonosc.udp_client import SimpleUDPClient

    native_threading = eventlet.patcher.original("threading")
    real_send = app._qlc_send_raw

    async def slow_send(commands):
        await asyncio.sleep(SLOW_QLC_S)        # QLC+ answering late; the loop stays free
        await real_send(commands)

    app._qlc_send_raw = slow_send
    # The fixture library index is built once, on first use (a scan of every
    # .qxf, ~0.5 s): a cold start cost, not the per-cue wait measured here.
    app.fixture_definitions.get_definition("", "")

    stats.update(hub_lag_ms=0, midi_lag_ms=0, max_gap_ms=0, probes=0, midi=0, osc=0,
                 fires={}, cues_in_order=True, midi_in_order=True, osc_in_order=True)
    colors = ["red", "blue", "green", "amber", "white", "purple"]
    lists = {}
    for cl_id in (901, 902):
        cues = [{"at_ms": i * 100, "action": "adjust_color",
                 "parameters": {"color": colors[i % len(colors)], "intensity": "200"}}
                for i in range(int(seconds * 10))]
        lists[cl_id] = {"id": cl_id, "name": f"Slow {cl_id}", "cues": cues}

    fired = {cl_id: [] for cl_id in lists}
    real_fire_now = app._fire_cue_now

    def fire_now(cue_list_id, idx, *a, **k):
        fired.setdefault(cue_list_id, []).append(idx)
        return real_fire_now(cue_list_id, idx, *a, **k)

    app._fire_cue_now = fire_now

    midi_seen = []
    real_midi = app._handle_midi_message

    def handle_midi(port_name, parsed):
        sent_at = sent_midi.get(parsed["number"])
        if sent_at is not None:
            stats["midi_lag_ms"] = max(stats["midi_lag_ms"], round((native_time.monotonic() - sent_at) * 1000))
        midi_seen.append(parsed["number"])
        # A mapping that writes channels: waits on the slow QLC+ like a cue.
        app.set_channel_values([(1, parsed["number"])])
        return real_midi(port_name, parsed)

    app._handle_midi_message = handle_midi
    sent_midi = {}
    midi_done = native_threading.Event()

    def midi_port():                            # rtmidi's own (native) thread
        for n in range(int(seconds / 0.4)):
            sent_midi[n] = native_time.monotonic()
            app._on_midi_message("Stress port", [0x90, n, 100])
            native_time.sleep(0.4)
        midi_done.set()

    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    osc_seen = []

    class Actions:
        def __getattr__(self, name):
            def noop(*a, **k):
                return None
            return noop

        def activate_scene(self, name):
            osc_seen.append(int(name.removeprefix("Slow")))

    server = osc_backend.start_listener(osc_backend.OscConfig(enabled=True, listen_host="127.0.0.1",
                                                              listen_port=port), Actions())
    assert server is not None, "OSC listener failed to bind"
    client = SimpleUDPClient("127.0.0.1", port)

    def hub_probe(sent_at):
        stats["probes"] += 1
        stats["hub_lag_ms"] = max(stats["hub_lag_ms"], round((native_time.monotonic() - sent_at) * 1000))

    async def loop_chatter():                   # the loop thread deferring calls, as _emit does
        # At least a second from its own start: on a loaded machine the
        # setup above can use up the whole scenario time.
        stop_at = max(deadline, time.monotonic() + 1.0)
        while time.monotonic() < stop_at:
            app._call_on_hub(hub_probe, native_time.monotonic())
            await asyncio.sleep(0.02)

    def driver():
        for cl in lists.values():
            app._go_cue_list(cl)
        app._qlc_submit(loop_chatter())
        native_threading.Thread(target=midi_port, daemon=True).start()
        for i in range(20):
            client.send_message(f"/scene/Slow{i}", 1)
            eventlet.sleep(0.05)
        while time.monotonic() < deadline:
            eventlet.sleep(0.05)
        # Let every queued cue, MIDI message and probe finish against the slow QLC+.
        wait_until = time.monotonic() + 30
        while time.monotonic() < wait_until and (
                not midi_done.is_set() or len(midi_seen) < len(sent_midi)
                or any(len(fired[c]) < len(lists[c]["cues"]) for c in lists)):
            eventlet.sleep(0.05)
        eventlet.sleep(0.2)
        stats["fires"] = {c: len(v) for c, v in fired.items()}
        stats["cues_in_order"] = all(v == sorted(v) and len(v) == len(lists[c]["cues"]) for c, v in fired.items())
        stats["midi"] = len(midi_seen)
        stats["midi_in_order"] = midi_seen == list(range(len(sent_midi))) and len(sent_midi) > 0
        stats["osc"] = len(osc_seen)
        stats["osc_in_order"] = osc_seen == list(range(20))
        stats["ok"] = 1
        done[0] = True

    done = [False]

    def ticker():
        last = native_time.monotonic()
        while not done[0]:
            eventlet.sleep(0.01)
            now = native_time.monotonic()
            stats["max_gap_ms"] = max(stats["max_gap_ms"], round((now - last) * 1000))
            last = now

    return [eventlet.spawn(driver), eventlet.spawn(ticker)]


EXTRA_SCENARIOS["slowqlc"] = _slowqlc


def _osc():
    import socket

    import osc_backend
    from pythonosc.udp_client import SimpleUDPClient

    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()

    scenes = []

    class Actions:
        def __getattr__(self, name):
            def noop(*a, **k):
                return None
            return noop

        def activate_scene(self, name):
            scenes.append(name)

    cfg = osc_backend.OscConfig(enabled=True, listen_host="127.0.0.1", listen_port=port)
    server = osc_backend.start_listener(cfg, Actions())
    assert server is not None, "OSC listener failed to bind"
    client = SimpleUDPClient("127.0.0.1", port)

    def sender():
        for i in range(OSC_PACKETS):
            client.send_message(f"/scene/Stress{i}", 1)
            eventlet.sleep(0.01)
        # The listener must handle them from the hub, not on a starved loop.
        wait_until = time.monotonic() + 5
        while len(scenes) < OSC_PACKETS and time.monotonic() < wait_until:
            eventlet.sleep(0.02)
        stats["ok"] = len(scenes)
    return [eventlet.spawn(sender)]


DECODE_MAX_GAP_S = 0.25


def _decode():
    import array
    import math
    import tempfile
    import wave
    from pathlib import Path

    tmp = Path(tempfile.mkdtemp(prefix="decode-stress-"))
    app.CUE_AUDIO_DIR = tmp / "audio"
    app.CUE_LISTS_FILE = tmp / "cue_lists.json"
    app.CUE_AUDIO_IMPORT_ROOTS = (tmp,)
    song = tmp / "song.wav"
    rate = 44100
    second = array.array("h")
    for i in range(rate):
        v = int(12000 * math.sin(2 * math.pi * 220 * i / rate))
        second.extend((v, v))
    with wave.open(str(song), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(second.tobytes() * 180)

    # The bucketing must run in the thread pool, never on the hub's thread.
    import waveform
    hub_thread = eventlet.patcher.original("threading").get_ident()
    real_feed = waveform.Envelope.feed
    stats["fed_on_hub"] = 0

    def feed(self, channels):
        if eventlet.patcher.original("threading").get_ident() == hub_thread:
            stats["fed_on_hub"] += 1
        return real_feed(self, channels)

    waveform.Envelope.feed = feed

    client = app.app.test_client()
    made = client.post("/api/cue_lists", json={"name": "Stress song", "cues": [{"at_ms": 0, "action": "blackout"}]})
    cl_id = made.get_json()["cue_list"]["id"]
    done = {"finished": False}
    gaps = []

    def attacher():
        r = client.post(f"/api/cue_lists/{cl_id}/audio/attach", json={"path": str(song)})
        body = r.get_json()
        if r.status_code == 200 and body["audio"]["duration_ms"] == 180_000:
            stats["ok"] += 1
        else:
            stats["other"] += 1
            print("attach failed:", r.status_code, body, file=real_stderr)
        stats["decoder"] = "ffmpeg" if app._ffmpeg_path() else "wav"
        stats["seconds"] = body.get("seconds")
        done["finished"] = True

    def ticker():
        last = native_time.monotonic()
        while not done["finished"]:
            eventlet.sleep(0.01)
            now = native_time.monotonic()
            gaps.append(now - last)
            last = now
        stats["max_gap_ms"] = round(max(gaps) * 1000) if gaps else None
        stats["ticks"] = len(gaps)

    return [eventlet.spawn(attacher), eventlet.spawn(ticker)]


# saves: scene renames through the real route while every fsync takes
# 200 ms, as on a slow SD card (#413): the workspace write and its
# fsync must run in the thread pool, never on the hub's thread, and a
# ticker greenlet's longest gap must stay under 120 ms.
SAVES = 5
SAVES_MAX_GAP_S = 0.12


def _saves():
    import shutil
    import tempfile
    from pathlib import Path

    tmp = Path(tempfile.mkdtemp(prefix="saves-stress-"))
    ws = tmp / "workspace.qxw"
    shutil.copy(Path(src) / "tests" / "fixtures" / "sample.qxw", ws)
    app.WORKSPACE_PATH = ws

    hub_thread = eventlet.patcher.original("threading").get_ident()
    real_fsync = os.fsync
    stats["fsyncs"] = 0
    stats["fsync_on_hub"] = 0

    def slow_fsync(fd):
        stats["fsyncs"] += 1
        if eventlet.patcher.original("threading").get_ident() == hub_thread:
            stats["fsync_on_hub"] += 1
        native_time.sleep(0.2)
        return real_fsync(fd)

    os.fsync = slow_fsync
    client = app.app.test_client()
    done = {"finished": False}
    gaps = []

    def saver():
        for i in range(SAVES):
            r = client.patch("/api/scenes/1", json={"name": f"Stress {i}"})
            if r.status_code == 200:
                stats["ok"] += 1
            else:
                stats["other"] += 1
                print("rename failed:", r.status_code, r.get_data(as_text=True)[:200], file=real_stderr)
        stats["renamed"] = 'Name="Stress 4"' in ws.read_text()
        done["finished"] = True

    def ticker():
        last = native_time.monotonic()
        while not done["finished"]:
            eventlet.sleep(0.01)
            now = native_time.monotonic()
            gaps.append(now - last)
            last = now
        stats["max_gap_ms"] = round(max(gaps) * 1000) if gaps else None
        stats["ticks"] = len(gaps)

    return [eventlet.spawn(saver), eventlet.spawn(ticker)]


EXTRA_SCENARIOS["saves"] = _saves


def _desktop():
    import tempfile
    from pathlib import Path

    import fake_qlc

    folder = Path(tempfile.mkdtemp(prefix="lights-desktop-"))
    workspace = folder / "workspace.qxw"
    workspace.write_text("<Workspace/>\n")
    host = app.DesktopHost(workspace=workspace, run_dir=folder / "qlc",
                           env={"QLC_BIN": str(fake_qlc.install(folder / "bin"))},
                           on_event=app._qlc_process_event,
                           stop_sleep=lambda s: app._native_time_module().sleep(s))
    app.HOST = host
    host.start(spawn=lambda loop: eventlet.spawn(loop))
    stats.update(reloads=0, crashes=0, max_gap_ms=0)

    def driver():
        while time.monotonic() < deadline:
            eventlet.sleep(0.4)
            if app._restart_qlc().get("reloaded"):
                stats["reloads"] += 1
        before = host.supervisor.starts
        host.supervisor._proc.kill()
        while host.supervisor.starts == before and time.monotonic() < deadline + 10:
            eventlet.sleep(0.05)
        stats["crashes"] = host.supervisor.crashes
        stats["ok"] = int(host.supervisor.starts > before)
        child = host.supervisor._proc
        host.stop()
        stats["child_left"] = child.poll() is None

    def ticker():
        last = time.monotonic()
        while time.monotonic() < deadline:
            eventlet.sleep(0.01)
            now = time.monotonic()
            stats["max_gap_ms"] = max(stats["max_gap_ms"], round((now - last) * 1000))
            last = now

    async def chatter():
        while time.monotonic() < deadline:
            app._call_on_hub(app.log.info, "desktop_stress")
            await asyncio.sleep(0.01)

    asyncio.run_coroutine_threadsafe(chatter(), app._qlc_loop)
    return [eventlet.spawn(driver), eventlet.spawn(ticker)]


def _events():
    import tempfile
    import types
    from pathlib import Path

    from flask import Flask

    seen = {"seq": [], "fired": set(), "off_hub": 0, "slow": 0, "broken": 0, "late": 0}
    state = {"emitted": 0, "unloaded": False, "listeners": []}

    def good(event_type, data):
        if app._native_ident() != app._hub_thread_ident:
            seen["off_hub"] += 1
        if state["unloaded"]:
            seen["late"] += 1
        if event_type == "qlc_reconnect":
            seen["seq"].append(data["n"])
        else:
            seen["fired"].add(data["fired"])

    def broken(_type, _data):
        seen["broken"] += 1
        raise RuntimeError("callback boom")

    def slow(_type, _data):
        seen["slow"] += 1
        eventlet.sleep(0.05)

    def register(ctx):
        for callback in (good, broken, slow):
            ctx.on_event(["qlc_reconnect", "cue_stack"], callback)

    core = app.extensions.Core(data_dir=Path(tempfile.mkdtemp()), log=app.log,
                               call_on_hub=app._call_on_hub, events=app.EVENT_BUS)
    entry = types.SimpleNamespace(name="stress", dist=None, load=lambda: register)
    registry = app.extensions.load_all(Flask("stress"), core, {}, entry_points=[entry])

    def spawn(target, _name):
        state["listeners"].append(eventlet.spawn(target))
    registry.start_services(spawn=spawn, spawn_native=spawn)

    async def emitter():
        while time.monotonic() < deadline:
            app._emit("qlc_reconnect", {"n": state["emitted"]})
            state["emitted"] += 1
            await asyncio.sleep(0.002)

    app._qlc_submit(emitter())
    operators = _stack()

    def checker():
        gap, last = 0.0, time.monotonic()
        while time.monotonic() < deadline or any(not w.dead for w in operators):
            eventlet.sleep(0.01)
            now = time.monotonic()
            gap, last = max(gap, now - last), now
        eventlet.sleep(0.5)                       # the drainer and the good callback catch up
        registry.unload("stress")
        state["unloaded"] = True
        for _ in range(20):
            app._emit("qlc_reconnect", {"n": -1})
        eventlet.sleep(0.3)
        fired = app._cue_stack_state()["fired"]
        stats.update(emitted=state["emitted"], received=len(seen["seq"]), fires=fired,
                     fires_seen=len(seen["fired"] - {0}), slow=seen["slow"], broken=seen["broken"],
                     off_hub=seen["off_hub"], late=seen["late"], max_gap_ms=round(gap * 1000))
        stats["in_order"] = seen["seq"] == list(range(state["emitted"]))
        stats["listeners_left"] = sum(1 for g in state["listeners"] if not g.dead)

    return operators + [eventlet.spawn(checker)]


FAKE_QLC_WS = """
import asyncio, itertools, json, websockets
numbers = itertools.count()

async def handle(ws):
    number = next(numbers)
    async for message in ws:
        print(json.dumps([number, message]), flush=True)
        if message == "DROP":
            await ws.close()

async def main():
    async with websockets.serve(handle, "127.0.0.1", 0) as server:
        print(server.sockets[0].getsockname()[1], flush=True)
        await asyncio.Future()

asyncio.run(main())
"""
PREVIEW_DROPS = 2


# fixtures: a cold fixture library of 2,000 definitions (#438): the startup
# warm-up builds the index while hub greenlets look modes up and
# a fixture-profile edit rebuilds it. The scans must run in the
# thread pool, never on the hub's thread: a ticker greenlet's
# longest gap stays under 250 ms and every lookup finds its mode.
FIXTURE_COPIES = 500
# Parsing 2,000 files in a pool thread still shares the interpreter lock
# with the hub: the same allowance as decode's CPU-bound pool work.
FIXTURES_MAX_GAP_MS = 250


def _fixtures():
    """Building the fixture index must never hold up the hub (#438)."""
    import tempfile
    from pathlib import Path

    fd = app.fixture_definitions
    tmp = Path(tempfile.mkdtemp(prefix="fixture-index-"))
    library, user = tmp / "system", tmp / "user"
    library.mkdir()
    user.mkdir()
    sources = sorted((Path(src) / "tests" / "fixtures" / "qxf").glob("*.qxf"))
    for path in sources:
        text = path.read_text()
        model = text.split("<Model>", 1)[1].split("</Model>", 1)[0]
        for i in range(FIXTURE_COPIES):
            (library / f"{path.stem}-{i}.qxf").write_text(
                text.replace(f"<Model>{model}</Model>", f"<Model>{model} {i}</Model>"))
    expected = len(sources) * FIXTURE_COPIES
    fd.SYSTEM_FIXTURE_DIR, fd.USER_FIXTURE_DIR = library, user
    fd._index_built = False

    hub_thread = eventlet.patcher.original("threading").get_ident()
    real_scan = fd._scan
    stats.update(scanned_on_hub=0, lookups=0, misses=0, max_gap_ms=0, indexed=0)

    def scan(base):
        if eventlet.patcher.original("threading").get_ident() == hub_thread:
            stats["scanned_on_hub"] += 1
        return real_scan(base)

    fd._scan = scan
    done = [False]
    warm = getattr(app, "_warm_fixture_index", fd.index_size)

    def looker():
        while time.monotonic() < deadline:
            i = random.randrange(FIXTURE_COPIES)
            mode = fd.get_mode("Chauvet", f"SlimPAR 56 {i}", "3-Ch")
            stats["lookups"] += 1
            stats["misses"] += mode is None
            eventlet.sleep(random.uniform(0, 0.02))

    def editor():                               # a fixture profile saved, then a full reload
        eventlet.sleep(0.2)
        fd.reload_user_definitions()
        fd.reload_definitions()
        stats["indexed"] = fd.index_size()

    def ticker():
        last = native_time.monotonic()
        while not done[0]:
            eventlet.sleep(0.01)
            now = native_time.monotonic()
            stats["max_gap_ms"] = max(stats["max_gap_ms"], round((now - last) * 1000))
            last = now

    workers = [eventlet.spawn(warm), eventlet.spawn(editor)] + [eventlet.spawn(looker) for _ in range(3)]

    def finisher():
        for w in workers:
            w.wait()
        done[0] = True
        stats["ok"] = 1
    stats["expected"] = expected
    return workers + [eventlet.spawn(ticker), eventlet.spawn(finisher)]


EXTRA_SCENARIOS["fixtures"] = _fixtures


def _preview():
    import json
    import subprocess

    server = subprocess.Popen([sys.executable, "-c", FAKE_QLC_WS], stdout=subprocess.PIPE, text=True)
    app.QLC_WS_URL = f"ws://127.0.0.1:{int(server.stdout.readline())}/qlcplusWS"
    app.MOCK_DMX = False
    app._preview_refresh_unpatch()
    unpatch = list(app._preview_unpatch)
    stats.update(max_gap_ms=0, connections=0, unpatched_first=False)
    scanning = [True]
    eventlet.spawn(app._preview_keeper_loop)

    def driver():
        for _ in range(PREVIEW_DROPS):
            app._qlc_run(app._qlc_send_commands(["CH|1|255", "DROP"]), timeout=5)
            dropped = app._qlc_ws
            while app._qlc_ws is dropped or app._qlc_ws is None:      # the keeper reconnects
                eventlet.sleep(0.05)
        app._qlc_run(app._qlc_send_commands(["CH|1|1", "END"]), timeout=5)
        seen = {}
        while True:
            number, message = json.loads(server.stdout.readline())
            seen.setdefault(number, []).append(message)
            if message == "END":
                break
        server.kill()
        stats["connections"] = len(seen)
        stats["unpatched_first"] = all(messages[:len(unpatch)] == unpatch for messages in seen.values())
        stats["ok"] = int(bool(unpatch))

    def scanner():
        app.dmx_discovery.scan_artnet([], timeout=1.5, targets=[("127.0.0.1", "127.0.0.1")], port=47999)
        scanning[0] = False

    def ticker():
        last = time.monotonic()
        while scanning[0]:
            eventlet.sleep(0.01)
            now = time.monotonic()
            stats["max_gap_ms"] = max(stats["max_gap_ms"], round((now - last) * 1000))
            last = now

    return [eventlet.spawn(driver), eventlet.spawn(scanner), eventlet.spawn(ticker)]


def _preshow():
    """DMX read-backs through the real bridge: the probe's writes run on the
    loop thread marked as a probe, so alone they never count as DMX output;
    then read-backs beside hand-set channels, which do. Then whole pre-show
    checks, two at a time (one read-back between them), whose snapshot and
    SD card checks run in the thread pool while a ticker watches the hub."""
    stats.update(readbacks=0, readback_fails=0, probe_counted=False, writes_counted=False,
                 reports=0, report_readback_fails=0, max_gap_ms=0)
    app._last_dmx_write_ts = None
    for i in range(3):
        app._snapshot_save(f"Stress {i}")

    def reporter():
        report = app._preshow_report()
        stats["reports"] += 1
        line = next(c for c in report["checks"] if c["id"] == "dmx_readback")
        stats["report_readback_fails"] += line["status"] != "ok"

    def ticker(until):
        last = time.monotonic()
        while time.monotonic() < until:
            eventlet.sleep(0.01)
            now = time.monotonic()
            stats["max_gap_ms"] = max(stats["max_gap_ms"], round((now - last) * 1000))
            last = now

    def prober():
        while time.monotonic() < deadline - seconds / 2:
            result = app._dmx_readback()
            stats["readbacks"] += 1
            stats["readback_fails"] += result["status"] != "ok"
        stats["probe_counted"] = app._last_dmx_write_ts is not None
        writers = [eventlet.spawn(writer) for _ in range(3)]
        while time.monotonic() < deadline:
            app._dmx_readback()
            stats["readbacks"] += 1
        for w in writers:
            w.wait()
        stats["writes_counted"] = app._last_dmx_write_ts is not None
        tick = eventlet.spawn(ticker, time.monotonic() + 1e9)
        for _ in range(2):
            pair = [eventlet.spawn(reporter) for _ in range(2)]
            for r in pair:
                r.wait()
        tick.kill()
        call_all_checks()
        stats["ok"] = 1

    def call_all_checks():
        # Extension pre-show checks (Core.call_all): an eventlet.Timeout an
        # extension starts itself is that check's error, never the request's.
        def own_timeout():
            with eventlet.Timeout(0.01):
                eventlet.sleep(1)
        try:
            out = app._call_all_timed([own_timeout, eventlet.sleep, lambda: "fine"], 1.0)
            stats["own_timeout"] = [o for o, _v in out]
        except BaseException as e:      # noqa: BLE001 - recorded as the failure
            stats["own_timeout"] = f"raised {type(e).__name__}"
        t0 = time.monotonic()
        out = app._call_all_timed([lambda: eventlet.sleep(5), lambda: "x"], 0.3)
        stats["slow_check"] = [o for o, _v in out]
        stats["slow_check_s"] = round(time.monotonic() - t0, 2)
        # A request killed while it waits stops waiting, and takes its checks with it.
        seen = {}
        ran = []

        def waiter():
            try:
                app._call_all_timed([lambda: (eventlet.sleep(0.3), ran.append(1))], 5.0)
                seen["how"] = "returned"
            except BaseException as e:      # noqa: BLE001 - GreenletExit expected
                seen["how"] = type(e).__name__
        w = eventlet.spawn(waiter)
        eventlet.sleep(0.05)
        w.kill()
        eventlet.sleep(0.4)
        stats["killed_waiter"] = seen.get("how")
        stats["orphan_check_ran"] = bool(ran)

    def writer():
        while time.monotonic() < deadline:
            app._qlc_run(app._qlc_send_commands([f"CH|{random.randint(1, 8)}|{random.randint(0, 255)}"]),
                         timeout=2)
            eventlet.sleep(0.005)

    return [eventlet.spawn(prober)]


# summary: see the docstring. The commands are real (a shell sleeps), so a
# command run on the hub, or through the green subprocess, shows as a gap.
SUMMARY_PASSES = 16
SUMMARY_CMD_S = 0.1
SUMMARY_MAX_GAP_MS = 250


def _summary():
    import host as host_module
    stats.update(passes=0, commands=0, on_hub=0, green_subprocess=0, requests=0, failed_requests=0,
                 ready_requests=0, max_gap_ms=0, signals=0, tiers=[])
    hub = app._native_ident()
    green_subprocess = __import__("subprocess")

    def note():
        stats["commands"] += 1
        stats["on_hub"] += app._native_ident() == hub

    class SlowPi(host_module.PiHost):
        def _sleepy(self, output):
            note()
            result = self._run(f"sleep {SUMMARY_CMD_S}; printf '%s' '{output}'")
            return result

        def power_flags(self):
            return self._sleepy("throttled=0x0")

        def unit_states(self, units):
            out = self._sleepy("\\n".join(f"Id={u}\\nLoadState=loaded\\nActiveState=active\\n" for u in units.values()))
            found = host_module.parse_systemd_units(out["output"].replace("\\n", "\n"))
            return {label: host_module.unit_state_from_show(found.get(u)) for label, u in units.items()}

        def power_log(self):
            return self._sleepy("")

        def storage_log(self):
            return self._sleepy("")

        def clock_status(self):
            return self._sleepy("NTPSynchronized=yes")

        def wifi_status(self):
            return self._sleepy("yes:Studio:70")

        def cpu_temp_c(self):
            note()
            return 50.0

        def dmx_tty_devices(self):
            return []

    real_native = app._execute_command_native

    def checked_native(command):
        # The module it runs with must be the unpatched one.
        stats["green_subprocess"] += app._native_subprocess() is green_subprocess
        return real_native(command)

    app.HOST = SlowPi(lambda c: (_ for _ in ()).throw(AssertionError(f"green runner used: {c}")))
    app._execute_command_native = checked_native
    app.MOCK_DMX = False        # the Pi-only facts; nothing here reaches QLC+
    app.DIAG_SUMMARY_INTERVAL_S = 60.0
    done = []

    def driver():
        t0, m0 = time.time(), time.monotonic()
        for i in range(SUMMARY_PASSES):
            state = app._diag_summary_refresh(t0 + 60 * i, m0 + 60 * i)    # a minute apart on both clocks
            stats["passes"] += 1
            stats["tiers"].append(len(state["gather"]["tiers"]))
        stats["signals"] = len(app._diag_summary["signals"])
        stats["services"] = app._diag_summary["signals"]["services"][0]
        stats["ok"] = 1
        done.append(1)

    def requester():
        client = app.app.test_client()
        while not done:
            r = client.get("/api/diagnostics/summary")
            stats["requests"] += 1
            if r.status_code == 200:
                stats["ready_requests"] += 1
            elif r.status_code != 503:
                stats["failed_requests"] += 1
            eventlet.sleep(0.005)

    def ticker():
        last = time.monotonic()
        while not done:
            eventlet.sleep(0.01)
            now = time.monotonic()
            stats["max_gap_ms"] = max(stats["max_gap_ms"], round((now - last) * 1000))
            last = now

    return [eventlet.spawn(driver), eventlet.spawn(requester), eventlet.spawn(ticker)]


EXTRA_SCENARIOS["summary"] = _summary


# bundle: see the list above.
BUNDLES = 3
BUNDLE_MAX_GAP_MS = 250


def _bundle():
    import host as host_module
    import redact
    stats.update(built=0, refused=0, failed=0, commands=0, on_hub=0, redacted_on_hub=0, bytes=0, max_gap_ms=0)
    hub = app._native_ident()
    # A journal as long as the bundle asks for, with something to strike on each line.
    line = '2026-12-14T10:00:00+0000 lights gunicorn[9]: {"event": "x", "level": "info", "error": "token=abc123 y"}'

    class LoggingPi(host_module.PiHost):
        def read_log(self, source, lines):
            stats["commands"] += 1
            stats["on_hub"] += app._native_ident() == hub
            return self._run(f"sleep 0.2; yes '{line}' | head -n {lines}")

        def power_flags(self):
            return self._run("sleep 0.1; printf 'throttled=0x0'")

        def dmx_tty_devices(self):
            return []

    real_redact = redact.Redactor.log

    def checked_redact(self, text):
        stats["redacted_on_hub"] += app._native_ident() == hub
        return real_redact(self, text)

    redact.Redactor.log = checked_redact
    app.HOST = LoggingPi(lambda c: (_ for _ in ()).throw(AssertionError(f"green runner used: {c}")))
    app.MOCK_DMX = False        # the Pi-only facts; nothing here reaches QLC+
    conversation = app.chat_store.create_conversation(app.CHAT_DB_PATH, title="t")
    app.chat_store.append_messages(app.CHAT_DB_PATH, conversation, [{"role": "user", "content": "hello " * 500}] * 100)
    done = []

    def ask():
        r = app.app.test_client().post("/api/diagnostics/support_bundle", json={"snapshot": True, "chat": True})
        if r.status_code == 200:
            stats["built"] += 1
            stats["bytes"] = len(r.data)
        elif r.status_code == 429:
            stats["refused"] += 1
        else:
            stats["failed"] += 1

    def driver():
        for _ in range(BUNDLES):
            pair = [eventlet.spawn(ask), eventlet.spawn(ask)]
            for one in pair:
                one.wait()
        stats["ok"] = 1
        done.append(1)

    def ticker():
        last = time.monotonic()
        while not done:
            eventlet.sleep(0.01)
            now = time.monotonic()
            stats["max_gap_ms"] = max(stats["max_gap_ms"], round((now - last) * 1000))
            last = now

    return [eventlet.spawn(driver), eventlet.spawn(ticker)]


EXTRA_SCENARIOS["bundle"] = _bundle


# flashlimit: Chat tools starting a long, busy timeline again and again, each
# checked by simulating it, while a person sets levels and blacks out. Every
# simulation must run off the hub's thread, and a
# ticker greenlet's longest gap must stay under 250 ms: the check costs the
# model time, never the show. A blackout during a check must win over it.
FLASHLIMIT_CHECKS = 6
FLASHLIMIT_MAX_GAP_MS = 250


def _flashlimit():
    import flash_limits
    stats.update(checked=0, stopped=0, ran=0, on_hub=0, max_gap_ms=0, slowest_ms=0,
                 blackout_ms=0, blackouts=0)
    hub = app._native_ident()
    real = flash_limits.simulate

    def simulate(jobs, lights, max_hz, pause):
        stats["checked"] += 1
        stats["on_hub"] += app._native_ident() == hub
        began = native_time.monotonic()
        try:
            return real(jobs, lights * 80, max_hz, pause=pause)     # work for a Pi 3, on a faster machine
        finally:
            stats["slowest_ms"] = max(stats["slowest_ms"], round((native_time.monotonic() - began) * 1000))

    flash_limits.simulate = simulate
    client = app.app.test_client()
    cues = [{"at_ms": i * 500, "action": "adjust_brightness", "parameters": {"value": "100%" if i % 2 else "0"}}
            for i in range(600)]
    made = client.post("/api/cue_lists", json={"name": "Stress", "cues": cues}).get_json()["cue_list"]
    done = []

    def chat():
        for i in range(FLASHLIMIT_CHECKS):
            # Another start each time, so no answer comes from the cache.
            out = app._call_self("POST", f"/api/cue_lists/{made['id']}/go", {"at_ms": i * 1000},
                                 origin=flash_limits.AI)
            stats["stopped" if out.get("stopped") else "ran"] += 1
            app._stop_cue_list(made["id"])
            eventlet.sleep(0.4)
        stats["ok"] = 1
        done.append(1)

    def person():
        while not done:
            client.post("/api/channel", json={"fixture_id": 0, "channel": 0, "value": random.randrange(256)})
            began = time.monotonic()
            client.post("/api/blackout", json={})
            stats["blackout_ms"] = max(stats["blackout_ms"], round((time.monotonic() - began) * 1000))
            stats["blackouts"] += 1
            eventlet.sleep(0.7)

    def ticker():
        last = time.monotonic()
        while not done:
            eventlet.sleep(0.01)
            now = time.monotonic()
            stats["max_gap_ms"] = max(stats["max_gap_ms"], round((now - last) * 1000))
            last = now

    return [eventlet.spawn(chat), eventlet.spawn(person), eventlet.spawn(ticker)]


EXTRA_SCENARIOS["flashlimit"] = _flashlimit


# connections: two native threads (as rtmidi's is) send MIDI and an extension's
# messages and triggers while hub greenlets read the Connections page, with
# one extension whose status hangs. Every message and trigger must be recorded
# in order on the hub, the page must keep answering, the hung status must
# cost one request its second and be left alone after that, and a ticker
# greenlet's longest gap must stay under 250 ms.
CONNECTIONS_FIRES = 2000
CONNECTIONS_MAX_GAP_MS = 250


def _connections():
    import tempfile
    import types
    from pathlib import Path

    from flask import Flask

    native_threading = eventlet.patcher.original("threading")
    held, heard = {}, []
    stats.update(off_hub=0, hung=0, views=0, slow_views=0, max_gap_ms=0, fires_in_order=False, midi=0)

    def register(ctx):
        held["ctx"] = ctx
        held["link"] = ctx.add_connection("link", "Link", status=lambda: "connected")
        ctx.add_trigger("tick", "Tick", params=[{"id": "n", "type": "number"}], connection="link")

        def hang():
            stats["hung"] += 1
            eventlet.sleep(60)
        ctx.add_connection("stuck", "Stuck", status=hang)

    core = app.extensions.Core(data_dir=Path(tempfile.mkdtemp()), log=app.log, call_on_hub=app._call_on_hub,
                               call_all=app._call_all_timed)
    entry = types.SimpleNamespace(name="stress", dist=None, load=lambda: register)
    registry = app.extensions.load_all(Flask("stress"), core, {}, entry_points=[entry])

    def listener(event):
        stats["off_hub"] += app._native_ident() != app._hub_thread_ident
        heard.append(event["values"]["n"])
    core.triggers.listen(listener)

    def device():
        for n in range(CONNECTIONS_FIRES):
            held["link"].received(f"tick {n}")
            held["ctx"].fire_trigger("tick", n=n)
            if n % 20 == 0:
                native_time.sleep(0.001)

    def controller():
        for n in range(500):
            app._on_midi_message("Stress port", [0xB0, 7, n % 128])
            app._on_midi_message("Stress port", [0x90, 60, 100])
            native_time.sleep(0.001)

    for target in (device, controller):
        native_threading.Thread(target=target, daemon=True).start()
    done = []

    def page():
        for _ in range(40):
            began = time.monotonic()
            view = registry.connections_view()
            assert [c["id"] for c in view["connections"]] == ["stress.link", "stress.stuck"]
            app.EXTENSIONS.connections_view()
            stats["views"] += 1
            stats["slow_views"] += time.monotonic() - began > 0.5
            eventlet.sleep(0.05)
        for _ in range(200):        # the drainer catches up
            if len(heard) >= CONNECTIONS_FIRES:
                break
            eventlet.sleep(0.05)
        stats["fires_in_order"] = heard == list(range(CONNECTIONS_FIRES))
        link = registry.connections_view()["connections"][0]
        stats["last_message"] = link["received"][0]["text"]
        triggers = {t["id"]: t["count"] for t in app.EXTENSIONS.connections_view()["triggers"]}
        stats["midi"] = triggers["midi_note"]
        stats["ok"] = 1
        done.append(1)

    def ticker():
        last = time.monotonic()
        while not done:
            eventlet.sleep(0.01)
            now = time.monotonic()
            stats["max_gap_ms"] = max(stats["max_gap_ms"], round((now - last) * 1000))
            last = now

    return [eventlet.spawn(page), eventlet.spawn(ticker)]


EXTRA_SCENARIOS["connections"] = _connections


# bindings: a native thread (as rtmidi's is) moves a fader and presses a pad
# bound in the trigger editor, whose actions each take 20 ms. Every run must
# be on the hub, the fader's binding must end on the value it stopped at, the
# pad's runs must be fewer than its presses (the ones that came while it ran
# were dropped, not queued without end), and the hub must never stall.
BINDINGS_MAX_GAP_MS = 250


def _bindings():
    import json as _json
    import tempfile
    from pathlib import Path

    native_threading = eventlet.patcher.original("threading")
    stats.update(off_hub=0, fader=[], pad=0, max_gap_ms=0, failed=0)
    app.TRIGGERS_FILE = Path(tempfile.mkdtemp()) / "triggers.json"
    app.TRIGGERS_FILE.write_text(_json.dumps({"bindings": [
        {"id": "b00000001", "trigger": {"id": "midi_control", "match": {"number": 7, "channel": 1}},
         "action": {"id": "grand_master", "values": {"percent": {"from": "value", "scale": [0, 127, 0, 100]}}}},
        {"id": "b00000002", "trigger": {"id": "midi_note", "match": {"number": 60, "pressed": True}},
         "action": {"id": "blackout", "values": {}}},
    ]}))
    app._midi_mappings_for_dispatch = lambda: []

    def core_call(method, path, body=None):
        stats["off_hub"] += app._native_ident() != app._hub_thread_ident
        eventlet.sleep(0.02)
        if path == "/api/grand_master":
            stats["fader"].append(body["percent"])
        else:
            stats["pad"] += 1
        return True, ""
    app._binding_core_call = core_call

    def controller():
        for n in range(300):
            app._on_midi_message("Stress port", [0xB0, 7, n % 128])
            if n % 3 == 0:
                app._on_midi_message("Stress port", [0x90, 60, 100])
                app._on_midi_message("Stress port", [0x80, 60, 0])
            native_time.sleep(0.001)
        app._on_midi_message("Stress port", [0xB0, 7, 127])
    native_threading.Thread(target=controller, daemon=True).start()
    done = []

    def watch():
        for _ in range(200):
            eventlet.sleep(0.05)
            if stats["fader"] and stats["fader"][-1] == 100 and not app._bindings_runner._busy:
                break
        eventlet.sleep(0.2)
        stats["failed"] = sum(not r["ok"] for r in app._bindings_runner.results.values())
        stats["fader_runs"], stats["fader"] = len(stats["fader"]), stats["fader"][-1:]
        stats["ok"] = 1
        done.append(1)

    def ticker():
        last = time.monotonic()
        while not done:
            eventlet.sleep(0.01)
            now = time.monotonic()
            stats["max_gap_ms"] = max(stats["max_gap_ms"], round((now - last) * 1000))
            last = now

    return [eventlet.spawn(watch), eventlet.spawn(ticker)]


EXTRA_SCENARIOS["bindings"] = _bindings


# clock: MIDI clock at 300 BPM from a native thread, through the listener's
# own callback, while effects follow it on the QLC+ loop, requests read and
# change the tempo's order, and the clock comes and goes. The callback must
# never wait for the hub or the loop.
CLOCK_MAX_TICK_MS = 100


def _clock():
    import tempfile
    from pathlib import Path

    import effects as fx_mod
    native_threading = eventlet.patcher.original("threading")
    tmp = Path(tempfile.mkdtemp())
    app.EFFECTS_FILE = tmp / "effects.json"
    app.TEMPO_SETTINGS_FILE = tmp / "tempo.json"
    stats.update(ticks=0, slowest_tick_ms=0, monitored=0, sources=[], failed=0)
    defs = []
    for i, mode in enumerate(("tap", "audio")):
        e, err = fx_mod.normalize({"name": f"FX {i}", "type": "dimmer_pulse", "speed": {"mode": mode}, "beats": 1})
        assert err is None, err
        defs.append({"id": i + 1, **e})
    app._save_effects({"effects": defs, "next_id": 3})

    class Port:
        def ignore_types(self, **_kw):
            pass

    listener = app._midi_listener
    listener._ports["Stress clock"] = Port()
    real = listener._dispatch_fn
    listener._dispatch_fn = lambda *a: (stats.update(monitored=stats["monitored"] + 1), real(*a))
    callback = listener._make_callback("Stress clock")
    over = native_threading.Event()

    def port_thread():                          # rtmidi's own (native) thread
        began = native_time.monotonic()
        callback(([0xFA], 0.0))
        while not over.is_set():
            t = native_time.monotonic()
            if (t - began) % 4 < 2.4:           # there for a while, then gone for longer than a drop-out
                callback(([0xF8], 0.0))
                stats["ticks"] += 1
                stats["slowest_tick_ms"] = max(stats["slowest_tick_ms"],
                                               round((native_time.monotonic() - t) * 1000, 2))
            native_time.sleep(60 / 300 / 24)

    stop_at = time.monotonic() + max(seconds, 8.0)
    client = app.app.test_client()

    def driver():
        native_threading.Thread(target=port_thread, daemon=True).start()
        d = client.post("/api/tempo", json={"midi_port": "Stress clock", "order": ["midi_clock", "fixed"]}).get_json()
        stats["failed"] += not d["success"]
        for e in defs:
            app._fx_start(e["id"])
        while time.monotonic() < stop_at:
            app._tempo_tick()
            source = client.get("/api/tempo").get_json()["source"]
            if source not in stats["sources"]:
                stats["sources"].append(source)
            eventlet.sleep(0.02)
        over.set()
        app._fx_stop(None)
        stats["ok"] = 1

    def switcher():
        n = 0
        while time.monotonic() < stop_at - 4:
            n += 1
            order = None if n % 5 == 0 else ["midi_clock", "fixed"]
            d = client.post("/api/tempo", json={"order": order, "fixed_bpm": 60 + n % 100}).get_json()
            stats["failed"] += not d["success"]
            eventlet.sleep(0.05)
        client.post("/api/tempo", json={"order": ["midi_clock", "fixed"]})

    return [eventlet.spawn(driver), eventlet.spawn(switcher)]


EXTRA_SCENARIOS["clock"] = _clock


SCENARIOS = {"log": _log_from_loop, "emit": _emit_from_loop, "calls": _calls, "wedge": _wedge, "stack": _stack,
             "fx": _fx, "strobe": _strobe, "osc": _osc, "decode": _decode, "desktop": _desktop,
             "events": _events, "preview": _preview, "preshow": _preshow}
workers = {**SCENARIOS, **EXTRA_SCENARIOS}[scenario]()

watch_end = deadline + 20
while any(not w.dead for w in workers) and time.monotonic() < watch_end:
    eventlet.sleep(0.1)
stuck = sum(1 for w in workers if not w.dead)
alive = _loop_alive()
cross_thread = captured.getvalue().count("Cannot switch to a different thread")
passed = alive and not cross_thread and not stuck
if scenario == "wedge":
    passed = passed and stats["ok"] == 1 and app._qlc_loop_restarts == 1
if scenario == "slowqlc":
    passed = (passed and stats["ok"] == 1 and stats["cues_in_order"] and stats["midi_in_order"]
              and stats["osc_in_order"] and stats["probes"] > 0
              and stats["hub_lag_ms"] < SLOWQLC_MAX_HUB_LAG_MS
              and stats["midi_lag_ms"] < SLOWQLC_MAX_MIDI_LAG_MS
              and stats["max_gap_ms"] < SLOWQLC_MAX_GAP_MS)
if scenario == "osc":
    passed = passed and stats["ok"] == OSC_PACKETS
if scenario == "events":
    passed = (passed and stats["emitted"] > 0 and stats["in_order"] and stats["fires"] > 0
              and stats["fires_seen"] == stats["fires"] and stats["slow"] > 0 and stats["broken"] > 0
              and not stats["off_hub"] and not stats["late"] and not stats["listeners_left"]
              and stats["max_gap_ms"] < 1000)
if scenario == "fixtures":
    passed = (passed and stats["ok"] == 1 and not stats["scanned_on_hub"] and stats["lookups"] > 0
              and not stats["misses"] and stats["indexed"] == stats["expected"]
              and stats["max_gap_ms"] < FIXTURES_MAX_GAP_MS)
if scenario == "desktop":
    passed = (passed and stats["ok"] == 1 and stats["reloads"] > 0 and not stats["child_left"]
              and stats["max_gap_ms"] < 1000)
if scenario == "preview":
    passed = (passed and stats["ok"] == 1 and stats["connections"] == PREVIEW_DROPS + 1
              and stats["unpatched_first"] and stats["max_gap_ms"] < 500)
if scenario == "preshow":
    passed = (passed and stats["ok"] == 1 and stats["readbacks"] > 0 and not stats["readback_fails"]
              and not stats["probe_counted"] and stats["writes_counted"]
              and stats["reports"] == 4 and not stats["report_readback_fails"] and stats["max_gap_ms"] < 500
              and stats["own_timeout"] == ["error", "ok", "ok"]
              and stats["slow_check"] == ["timeout", "ok"] and stats["slow_check_s"] < 1
              and stats["killed_waiter"] == "GreenletExit" and not stats["orphan_check_ran"])
if scenario == "saves":
    passed = (passed and stats["ok"] == SAVES and stats["renamed"] and stats["fsyncs"] >= SAVES
              and stats["fsync_on_hub"] == 0 and (stats.get("max_gap_ms") or 1e9) < SAVES_MAX_GAP_S * 1000)
if scenario == "decode":
    passed = (passed and stats["ok"] == 1 and (stats.get("max_gap_ms") or 1e9) < DECODE_MAX_GAP_S * 1000
              and stats["fed_on_hub"] == 0)
if scenario == "bundle":
    passed = (passed and stats["ok"] == 1 and stats["built"] == BUNDLES and stats["refused"] == BUNDLES
              and not stats["failed"] and stats["commands"] == BUNDLES * 4 and not stats["on_hub"]
              and not stats["redacted_on_hub"] and stats["bytes"] > 1000 and stats["max_gap_ms"] < BUNDLE_MAX_GAP_MS)
if scenario == "flashlimit":
    passed = (passed and stats["ok"] == 1 and stats["checked"] == FLASHLIMIT_CHECKS and not stats["on_hub"]
              and stats["ran"] + stats["stopped"] == FLASHLIMIT_CHECKS
              and stats["blackouts"] > 0 and stats["blackout_ms"] < 1000
              and stats["max_gap_ms"] < FLASHLIMIT_MAX_GAP_MS)
if scenario == "connections":
    passed = (passed and stats["ok"] == 1 and stats["fires_in_order"] and not stats["off_hub"]
              and stats["last_message"] == f"tick {CONNECTIONS_FIRES - 1}" and stats["midi"] == 500
              and stats["hung"] == 1 and stats["slow_views"] == 1 and stats["views"] == 40
              and stats["max_gap_ms"] < CONNECTIONS_MAX_GAP_MS)
if scenario == "bindings":
    passed = (passed and stats["ok"] == 1 and not stats["off_hub"] and not stats["failed"]
              and stats["fader"] == [100] and 0 < stats["fader_runs"] < 301
              and 0 < stats["pad"] < 100 and stats["max_gap_ms"] < BINDINGS_MAX_GAP_MS)
if scenario == "clock":
    passed = (passed and stats["ok"] == 1 and stats["ticks"] > 200 and not stats["monitored"] and not stats["failed"]
              and {"midi_clock", "fixed"} <= set(stats["sources"]) and stats["slowest_tick_ms"] < CLOCK_MAX_TICK_MS)
if scenario == "summary":
    passed = (passed and stats["ok"] == 1 and stats["passes"] == SUMMARY_PASSES and stats["commands"] > 0
              and stats["on_hub"] == 0 and stats["green_subprocess"] == 0 and not stats["failed_requests"]
              and stats["ready_requests"] > 0 and stats["signals"] == 13 and stats["services"] == "ok"
              and stats["tiers"][:2] == [3, 1] and stats["max_gap_ms"] < SUMMARY_MAX_GAP_MS)
print(f"RESULT scenario={scenario} passed={passed} loop_alive={alive} stuck={stuck} "
      f"cross_thread_switches={cross_thread} restarts={app._qlc_loop_restarts} stats={stats}",
      file=real_stderr)
real_stderr.flush()
os._exit(0 if passed else 1)
