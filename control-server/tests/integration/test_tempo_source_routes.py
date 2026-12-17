"""What sets the tempo: /api/tempo, what follows it, and what Chat's flash
limit does when the tempo changes under an effect."""
import asyncio
import json

import flash_guard
import flash_limits
import midi_clock
import pytest
import tempo_sources

from tests.integration.test_flash_limit_routes import ai, effect

AI = flash_limits.AI


class Rig:
    """The app on a clock the test moves, with effects that really run."""

    def __init__(self, client, app_module, monkeypatch):
        self.client, self.app, self.t = client, app_module, 1000.0
        self.sent: list = []            # (time, {channel: value})
        self.ticks_bpm = None
        self.next_tick = None
        monkeypatch.setattr(app_module, "_fx_clock", lambda: self.t)

        async def send(commands):
            values = {}
            for command in commands:
                parts = command.split("|")
                if parts[0] == "CH":
                    values[int(parts[1])] = int(parts[2])
            self.sent.append((self.t, values))
        monkeypatch.setattr(app_module, "_qlc_send_commands", send)

    def post(self, **body):
        r = self.client.post("/api/tempo", json=body)
        assert r.status_code == 200, r.get_json()
        return r.get_json()

    def get(self):
        return self.client.get("/api/tempo").get_json()

    def clock(self, bpm, start=False):
        """MIDI clock from here on; None for silence."""
        self.ticks_bpm, self.next_tick = bpm, self.t
        if start:
            self.app._midi_clock.message([0xFA], self.t)

    def step(self, dt):
        end = self.t + dt
        while self.ticks_bpm and self.next_tick <= end:
            self.app._midi_clock.message([0xF8], self.next_tick)
            self.next_tick += 60 / self.ticks_bpm / 24
        self.t = end

    def idle(self, seconds):
        for _ in range(round(seconds / 0.25)):
            self.step(0.25)
            self.app._tempo_tick()

    def play(self, seconds, monkeypatch, at=(), runner=None):
        """Run the effects (or *runner*) for *seconds*, calling each (offset, fn) of *at*."""
        began, at = self.t, sorted(at, key=lambda x: x[0])
        ticked = [self.t]

        async def sleep(dt, *_a):
            self.step(max(dt, 0.001))
            if self.t - ticked[0] >= self.app.TEMPO_TICK_S:
                ticked[0] = self.t
                self.app._tempo_tick()
            while at and self.t - began >= at[0][0]:
                at.pop(0)[1]()
            if self.t - began >= seconds:
                raise asyncio.CancelledError
        with monkeypatch.context() as m:
            m.setattr(self.app.asyncio, "sleep", sleep)
            loop = asyncio.new_event_loop()
            try:
                with pytest.raises(asyncio.CancelledError):
                    loop.run_until_complete((runner or self.app._run_effects_async)())
            finally:
                loop.close()

    def flashes(self, channel):
        """The busiest second of *channel*: how often it flashed. (A frame short
        of a second: turns are seen a frame apart, and 3 in a second is fine.)"""
        counter, turns = flash_limits.FlashCounter(0), []
        for t, values in self.sent:
            if channel in values and counter.add(values[channel], t):
                turns.append(t)
        return max((sum(1 for x in turns if t <= x < t + 0.96) for t in turns), default=0) / 2

    def peaks(self, channel):
        """When *channel* came up: each pulse's start."""
        out, last = [], 0
        for t, values in self.sent:
            if channel in values:
                if values[channel] > last + 60:
                    out.append(t)
                last = values[channel]
        return out


@pytest.fixture
def rig(flask_client, monkeypatch):
    import app as app_module
    client, _recorded = flask_client
    monkeypatch.setattr(app_module, "_flash_guard", flash_guard.Guard(app_module))
    monkeypatch.setattr(app_module, "get_current_channel_values", lambda *a, **k: {})
    monkeypatch.setattr(app_module, "_qlc_submit", lambda coro: coro.close())     # play() runs it
    monkeypatch.setattr(app_module, "_tempo_settings", tempo_sources.parse_settings(None))
    monkeypatch.setattr(app_module, "_tempo", tempo_sources.SharedTempo(app_module._tempo_source_list))
    monkeypatch.setattr(app_module, "_tempo_change", None)
    monkeypatch.setattr(app_module, "_midi_clock", midi_clock.MidiClock())
    monkeypatch.setattr(app_module, "_tempo_fixed_clock", type(app_module._fx_tap_clock)(min_bpm=10, max_bpm=300))
    monkeypatch.setattr(app_module, "_fx_tap_clock", type(app_module._fx_tap_clock)(min_bpm=10, max_bpm=300))
    monkeypatch.setattr(app_module, "_fx_tap_bpm", None)
    monkeypatch.setattr(app_module, "_fx_running", {})
    monkeypatch.setattr(app_module, "_fx_base", {})
    events = []
    monkeypatch.setattr(app_module, "_emit", lambda kind, data=None, **_k: events.append((kind, data)))
    rig = Rig(client, app_module, monkeypatch)
    rig.events = events
    yield rig
    app_module._midi_listener.set_clock_port(None)


ORDER = ["midi_clock", "audio", "tap", "fixed"]


class TestRoute:
    def test_off_until_someone_picks(self, rig):
        d = rig.get()
        assert d["order"] is None and d["source"] is None and d["bpm"] is None
        assert [s["id"] for s in d["sources"]] == ORDER == d["default_order"]
        assert not any(s["in_order"] or s["driving"] for s in d["sources"])
        assert "shared" not in rig.client.get("/api/effects").get_json()

    def test_the_order_is_kept(self, rig):
        d = rig.post(order=["tap", "fixed"], fixed_bpm=96)
        assert d["source"] == "fixed" and d["label"] == "Fixed BPM" and d["bpm"] == 96
        assert json.loads(rig.app.TEMPO_SETTINGS_FILE.read_text()) == {
            "order": ["tap", "fixed"], "midi_port": None, "fixed_bpm": 96.0}
        rig.app._tempo.configure(None, rig.t)
        rig.app._tempo_settings = tempo_sources.parse_settings(None)
        rig.app._tempo_restore()                                   # a restart
        assert rig.get()["order"] == ["tap", "fixed"] and rig.get()["bpm"] == 96

    @pytest.mark.parametrize("body", [
        None, {}, [], {"order": []}, {"order": "tap"}, {"order": ["tap", "tap"]}, {"order": ["nope"]},
        {"fixed_bpm": 0}, {"fixed_bpm": "fast"}, {"fixed_bpm": 1000}, {"midi_port": ""}, {"midi_port": 3}])
    def test_bad_requests_change_nothing(self, rig, body):
        r = rig.client.post("/api/tempo", json=body)
        assert r.status_code == 400 and r.get_json()["error"]
        assert not rig.app.TEMPO_SETTINGS_FILE.exists() and rig.get()["order"] is None

    def test_a_port_is_handed_to_the_listener(self, rig):
        before = rig.app._midi_clock
        d = rig.post(midi_port="DAW 24:0")
        assert d["midi"]["port"] == "DAW 24:0" and d["midi"]["connected"] is None and d["order"] is None
        assert rig.app._midi_listener._clock is rig.app._midi_clock is not before

    def test_it_can_be_switched_off_again(self, rig):
        rig.post(order=["fixed"])
        d = rig.post(order=None)
        assert d["order"] is None and d["source"] is None and rig.app._tempo.following() is None


class TestFallback:
    def test_midi_clock_drops_out_and_comes_back(self, rig):
        rig.clock(128, start=True)
        rig.idle(2)
        d = rig.post(order=["midi_clock", "fixed"], fixed_bpm=100)
        assert d["source"] == "midi_clock" and d["bpm"] == pytest.approx(128, abs=0.1) and d["midi"]["placed"]
        rig.events.clear()
        rig.clock(None)
        rig.idle(4)
        d = rig.get()
        assert d["source"] == "fixed" and d["bpm"] == 100
        c = d["last_change"]
        assert (c["reason"], c["from_label"], c["to_label"]) == ("dropped", "MIDI clock", "Fixed BPM")
        assert [data for kind, data in rig.events if kind == "tempo_source"] == [
            {"source": "fixed", "label": "Fixed BPM", "bpm": 100.0, "reason": "dropped", "previous": "midi_clock"}]
        rig.clock(128, start=True)
        rig.idle(5)
        d = rig.get()
        assert d["source"] == "midi_clock" and d["last_change"]["reason"] == "back"

    def test_with_nobody_left_the_tempo_carries_on(self, rig):
        rig.clock(128, start=True)
        rig.idle(2)
        rig.post(order=["midi_clock"])
        rig.clock(None)
        rig.idle(10)
        d = rig.get()
        assert d["source"] is None and d["bpm"] == pytest.approx(128, abs=0.1) and d["period_ms"]

    def test_taps_drive_at_once(self, rig):
        rig.post(order=["tap"])
        assert rig.get()["source"] is None
        rig.client.post("/api/effects/tempo", json={"bpm": 90})
        assert rig.get()["source"] == "tap" and rig.get()["bpm"] == 90

    def test_the_mic(self, rig, monkeypatch):
        from beat_clock import BeatClock
        mic = BeatClock(min_bpm=60, max_bpm=200)
        mic.align(rig.t, 110, rig.t)
        monkeypatch.setattr(rig.app._audio_engine, "beat_snapshot", lambda: (mic.snapshot(), 0.8))
        assert rig.post(order=["audio", "fixed"])["source"] == "audio"
        assert rig.get()["bpm"] == pytest.approx(110, abs=0.1)
        monkeypatch.setattr(rig.app._audio_engine, "beat_snapshot", lambda: (mic.snapshot(), 0.0))
        rig.idle(3)
        assert rig.get()["source"] == "fixed"

    def test_an_extensions_source(self, rig, monkeypatch):
        import extensions
        answer = {"bpm": 124, "beat_at": rig.t, "confidence": 1}
        source = extensions.ClockSource("decks.link", "decks", "Decks", lambda: answer)
        monkeypatch.setattr(rig.app.EXTENSIONS, "clock_sources", lambda: [source])
        d = rig.post(order=["decks.link", "fixed"])
        assert (d["source"], d["label"], d["bpm"]) == ("decks.link", "Decks", 124)
        monkeypatch.setattr(rig.app.EXTENSIONS, "clock_sources", lambda: [])       # uninstalled
        rig.idle(3)
        d = rig.get()
        assert d["source"] == "fixed"
        assert next(s for s in d["sources"] if s["id"] == "decks.link")["installed"] is False


class TestEffectsFollow:
    @pytest.mark.parametrize("mode", ["tap", "audio"])
    def test_pulses_land_on_the_clocks_beats(self, rig, monkeypatch, mode):
        e = effect(rig.client, speed={"mode": mode}, fixtures=[1])
        rig.clock(120, start=True)
        began = rig.t
        rig.idle(2)
        rig.post(order=["midi_clock"])
        rig.client.post(f"/api/effects/{e['id']}/start", json={})
        rig.play(4, monkeypatch)
        state = rig.client.get("/api/effects").get_json()
        assert state["shared"] == {"source": "midi_clock", "label": "MIDI clock", "bpm": pytest.approx(120, abs=0.1)}
        peaks = rig.peaks(1)[1:]
        assert len(peaks) >= 6
        off = [(t - began + 0.25) % 0.5 - 0.25 for t in peaks]
        assert max(off) - min(off) < 0.06                         # a frame or so of each other
        assert all(abs(x) < 0.15 for x in off)

    @pytest.mark.parametrize("bpm,steps", [(120, 12), (15, 2)])
    def test_an_audio_tempo_chase_steps_on_the_clocks_beats(self, rig, monkeypatch, bpm, steps):
        rig.post(order=["fixed"], fixed_bpm=bpm)
        began = rig.t
        rig.t += 0.1
        rig.play(steps * 60 / bpm, monkeypatch,
                 runner=lambda: rig.app._run_audio_chase_async("7", [[(1, 255)], [(1, 0)]]))
        times = [t - began for t, _v in rig.sent][1:]                 # the first step is at once
        assert len(times) in (steps - 1, steps)
        assert times == pytest.approx([(i + 1) * 60 / bpm for i in range(len(times))], abs=0.02)

    def test_without_an_order_midi_clock_moves_nothing(self, rig, monkeypatch):
        e = effect(rig.client, speed={"mode": "tap"}, fixtures=[1])
        rig.client.post("/api/effects/tempo", json={"bpm": 60})
        rig.clock(180, start=True)
        rig.client.post(f"/api/effects/{e['id']}/start", json={})
        rig.play(5, monkeypatch)
        assert len(rig.peaks(1)) in (5, 6)


class TestFlashLimit:
    """A clock can speed up after Chat's effect was let through."""

    def start(self, rig, monkeypatch, by_ai, bpm=120, **kw):
        e = effect(rig.client, speed={"mode": "audio"}, fixtures=[1], **kw)
        rig.clock(bpm, start=True)
        rig.idle(2)
        rig.post(order=["midi_clock"])
        path = f"/api/effects/{e['id']}/start"
        r = ai(rig.app, "POST", path, {}) if by_ai else rig.client.post(path, json={}).get_json()
        assert r["success"], r
        return e

    def test_chats_effect_goes_to_half_time(self, rig, monkeypatch):
        e = self.start(rig, monkeypatch, True)
        rig.play(12, monkeypatch, at=[(3, lambda: rig.clock(280))])
        assert rig.flashes(1) <= 3
        running = next(r for r in rig.app._fx_state()["running"] if r["id"] == e["id"])
        assert running["slowed"] == 2
        last = rig.peaks(1)[-6:]                                  # on every other beat, not stopped
        assert [b - a for a, b in zip(last, last[1:], strict=False)] == pytest.approx([2 * 60 / 280] * 5, abs=0.06)

    def test_a_persons_effect_is_left_alone(self, rig, monkeypatch):
        self.start(rig, monkeypatch, False)
        rig.play(12, monkeypatch, at=[(3, lambda: rig.clock(280))])
        assert rig.flashes(1) > 3.5

    def test_back_to_full_time_when_it_slows_down(self, rig, monkeypatch):
        e = self.start(rig, monkeypatch, True)
        rig.play(16, monkeypatch, at=[(3, lambda: rig.clock(280)), (9, lambda: rig.clock(120))])
        running = next(r for r in rig.app._fx_state()["running"] if r["id"] == e["id"])
        assert "slowed" not in running and rig.flashes(1) <= 3

    @pytest.mark.parametrize("bpms", [(170, 190, 175, 185), (60, 290, 70, 240)])
    def test_a_wandering_clock(self, rig, monkeypatch, bpms):
        self.start(rig, monkeypatch, True)
        rig.play(14, monkeypatch, at=[(2 + 3 * i, lambda b=b: rig.clock(b, start=True)) for i, b in enumerate(bpms)])
        assert rig.flashes(1) <= 3

    def test_an_order_picked_while_it_runs(self, rig, monkeypatch):
        rig.client.post("/api/effects/tempo", json={"bpm": 100})
        e = effect(rig.client, speed={"mode": "tap"}, fixtures=[1])
        assert ai(rig.app, "POST", f"/api/effects/{e['id']}/start", {})["success"]
        rig.clock(280, start=True)
        rig.idle(2)
        rig.play(8, monkeypatch, at=[
            (2, lambda: rig.app._tempo_apply({**rig.app._tempo_settings, "order": ["midi_clock"]}))])
        assert rig.flashes(1) <= 3

    def test_two_on_one_light_share_it(self, rig, monkeypatch):
        e = self.start(rig, monkeypatch, True)
        alone = rig.app._fx_running[e["id"]]["max_cycles"]
        other = effect(rig.client, name="Other", speed={"mode": "audio"}, fixtures=[1])
        rig.client.post(f"/api/effects/{other['id']}/start", json={})
        assert rig.app._fx_running[e["id"]]["max_cycles"] == alone / 2
        rig.client.post(f"/api/effects/{other['id']}/stop", json={})
        assert rig.app._fx_running[e["id"]]["max_cycles"] == alone

    def test_a_timeline_chat_started_counts_as_chats(self, rig):
        e = effect(rig.client, speed={"mode": "audio"}, fixtures=[1])
        with rig.app._played_for(AI):
            rig.app._fx_start(e["id"])
        assert rig.app._fx_running[e["id"]]["max_cycles"] > 0
        entry = {"origin": AI, "stopped": False}
        rig.app._if_still_running(entry, rig.app._fx_start, e["id"])
        assert rig.app._fx_running[e["id"]]["origin"] == AI
        rig.app._if_still_running({"stopped": False}, rig.app._fx_start, e["id"])
        assert "max_cycles" not in rig.app._fx_running[e["id"]]          # a person's timeline

    def test_who_set_a_timeline_and_a_stack_going_is_kept(self, rig):
        cues = [{"at_ms": 60000, "action": "adjust_brightness", "parameters": {"value": "50%"}}]
        cl = rig.client.post("/api/cue_lists", json={"name": "Song", "cues": cues}).get_json()["cue_list"]
        go = f"/api/cue_lists/{cl['id']}/go"
        try:
            assert ai(rig.app, "POST", go, {})["success"]
            assert rig.app._active_cue_lists[cl["id"]]["origin"] == AI
            assert rig.client.post(go, json={}).get_json()["success"]
            assert rig.app._active_cue_lists[cl["id"]]["origin"] == flash_limits.LOCAL
        finally:
            rig.app._stop_cue_list(cl["id"])
        stack = rig.client.post("/api/cue_stacks", json={
            "name": "Show", "cues": [{"number": n, "look": {"values": {"1": 10 * n}}} for n in (1, 2)]}).get_json()
        sid = stack["cue_stack"]["id"]
        assert ai(rig.app, "POST", f"/api/cue_stacks/{sid}/go", {})["success"]
        assert rig.app._stack_rt["origin"] == AI
        rig.client.post(f"/api/cue_stacks/{sid}/go", json={})
        assert rig.app._stack_rt["origin"] == flash_limits.LOCAL
        rig.client.post(f"/api/cue_stacks/{sid}/release", json={})

    def test_chats_speed_up_is_still_checked(self, rig, monkeypatch):
        self.start(rig, monkeypatch, True)
        assert ai(rig.app, "POST", "/api/effects/tempo", {"bpm": 290}).get("stopped")
