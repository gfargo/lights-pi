"""The flash limits on Chat's tool calls (flash_limits.py, flash_guard.py),
through the real routes and the real tool loops, with a scripted model."""
import json

import flash_guard
import flash_limits
import pytest

FAST = {"rate": 12}


@pytest.fixture(autouse=True)
def fresh_guard(patched_app, monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, "_flash_guard", flash_guard.Guard(app_module))
    monkeypatch.setattr(app_module, "_chat_allowed", {})
    monkeypatch.setattr(app_module, "_chat_half_turns", {})
    monkeypatch.setattr(app_module, "get_current_channel_values", lambda *a, **k: {})
    monkeypatch.setattr(app_module, "_qlc_submit", lambda coro: coro.close())   # no runner starts
    yield app_module
    app_module._do_blackout()


@pytest.fixture
def rig(flask_client, fresh_guard):
    """The test client, what reached QLC+, and the app module."""
    client, recorded = flask_client
    return client, recorded, fresh_guard


def ai(app_module, method, path, body=None, stopped=None):
    """What a Chat tool's request gets back."""
    return app_module._call_self(method, path, body, origin=flash_limits.AI, stopped=stopped)


def act(app_module, action, params=None, **extra):
    return ai(app_module, "POST", "/api/action", {"action": action, "parameters": params or {}, **extra})


def level(value, fixture=1, channel=0):
    """The body of a raw write; fixture 1 is a dimmer, 2 is RGB."""
    return {"fixture_id": fixture, "channel": channel, "value": value}


def scene(client, name, values):
    vals = "".join(f'<FixtureVal ID="{f}">{v}</FixtureVal>' for f, v in values.items())
    r = client.post("/api/scenes/save", json={
        "name": name, "scene_xml": f'<Function Type="Scene" Name="{name}">{vals}</Function>'})
    assert r.status_code == 200, r.get_json()
    return name


def effect(client, **kw):
    body = {"name": "Pulse", "type": "dimmer_pulse", "spread": 0, "beats": 1, "size": 1,
            "speed": {"mode": "bpm", "bpm": 120}, **kw}
    r = client.post("/api/effects", json=body)
    assert r.status_code == 200, r.get_json()
    return r.get_json()["effect"]


class TestStrobe:
    def test_fast_is_stopped_and_nothing_is_sent(self, rig):
        _c, recorded, app = rig
        r = act(app, "strobe", FAST)
        assert r["success"] is False and r["stopped"] is True and "12 Hz" in r["error"]
        assert recorded == []

    @pytest.mark.parametrize("rate", [3, "3hz", 1, "off", 0])
    def test_slow_runs(self, rig, rate):
        assert act(rig[2], "strobe", {"rate": rate})["success"] is True

    def test_a_person_strobes_as_before(self, rig):
        client, _r, app = rig
        r = client.post("/api/action", json={"action": "strobe", "parameters": FAST})
        assert r.status_code == 200 and r.get_json()["success"]
        assert app._flash_strobe["hz"] > 10

    def test_identify(self, rig):
        _c, _r, app = rig
        r = ai(app, "POST", "/api/fixtures/1/identify", {"pulses": 10, "duration": 1})
        assert r.get("stopped") and "10.0 times" in r["error"]


class TestRawChannels:
    @pytest.fixture
    def strobe_rig(self, rig, monkeypatch):
        """The RGB fixture's third channel read as a strobe."""
        _c, _r, app = rig
        real = app._fixture_channels_info

        def info(f):
            out = [dict(ci) for ci in real(f)]
            if int(f["id"]) == 2:
                out[2]["role"] = "strobe"
            return out
        monkeypatch.setattr(app, "_fixture_channels_info", info)
        return rig

    def test_a_strobe_channel_is_held_at_three_hz(self, strobe_rig):
        client, recorded, app = strobe_rig
        r = ai(app, "POST", "/api/channel", level(255, 2, 2))
        assert r["success"] is True and "3 Hz" in r["held"]
        assert recorded == ["CH|4|46"]
        recorded.clear()
        assert "held" not in ai(app, "POST", "/api/channel", level(30, 2, 2))
        assert recorded == ["CH|4|30"]
        recorded.clear()
        client.post("/api/channel", json=level(255, 2, 2))
        assert recorded == ["CH|4|255"]

    def test_other_channels_are_left_alone(self, rig):
        _c, recorded, app = rig
        assert "held" not in ai(app, "POST", "/api/channel", level(255, 2, 2))
        assert recorded == ["CH|4|255"]


class TestSwings:
    def flip(self, app, value):
        return ai(app, "POST", "/api/channel", level(value))

    def test_the_fourth_rise_in_a_second_is_stopped(self, rig, monkeypatch):
        _c, recorded, app = rig
        now = [100.0]
        monkeypatch.setattr(app._flash_guard, "_now", lambda: now[0])
        for _ in range(3):
            assert self.flip(app, 255)["success"] and self.flip(app, 0)["success"]
        r = self.flip(app, 255)
        assert r.get("stopped") and "in the last second" in r["error"]
        assert recorded[-1] == "CH|1|0"
        now[0] += 1.1
        assert self.flip(app, 255)["success"]

    def test_going_down_is_never_stopped(self, rig, monkeypatch):
        _c, recorded, app = rig
        monkeypatch.setattr(app._flash_guard, "_now", lambda: 100.0)
        for value in (255, 0, 255, 0, 255):
            self.flip(app, value)
        assert self.flip(app, 0)["success"] and recorded[-1] == "CH|1|0"

    def test_a_persons_writes_are_not_counted(self, rig, monkeypatch):
        client, _r, app = rig
        monkeypatch.setattr(app._flash_guard, "_now", lambda: 100.0)
        for _ in range(10):
            assert client.post("/api/channel", json=level(255)).status_code == 200
            assert client.post("/api/channel", json=level(0)).status_code == 200
        assert self.flip(app, 255)["success"]

    def test_fades_count_too(self, rig, monkeypatch):
        _c, _r, app = rig
        monkeypatch.setattr(app._flash_guard, "_now", lambda: 100.0)
        out = [act(app, "fade", {"target": t, "duration": 0}) for t in ("100%", "0") * 4]
        assert [r["success"] for r in out] == [True] * 6 + [False, True]


class TestEffects:
    def test_fast_is_stopped_slow_runs(self, rig):
        client, _r, app = rig
        fast, slow = effect(client, name="Fast", beats=0.25), effect(client, name="Slow")
        r = ai(app, "POST", f"/api/effects/{fast['id']}/start")
        assert r.get("stopped") and "Fast flashes 8 times a second" in r["error"]
        assert not app._fx_running
        assert ai(app, "POST", f"/api/effects/{slow['id']}/start")["success"]
        assert list(app._fx_running) == [slow["id"]]

    def test_a_person_starts_it(self, rig):
        client, _r, app = rig
        fast = effect(client, beats=0.25)
        assert client.post(f"/api/effects/{fast['id']}/start").status_code == 200
        assert fast["id"] in app._fx_running

    def test_creating_and_editing(self, rig):
        client, _r, app = rig
        body = {"name": "New", "type": "dimmer_pulse", "spread": 0, "beats": 0.25, "size": 1,
                "speed": {"mode": "bpm", "bpm": 120}}
        assert ai(app, "POST", "/api/effects", body).get("stopped")
        slow = effect(client, name="Slow")
        assert ai(app, "PATCH", f"/api/effects/{slow['id']}", {"beats": 0.25}).get("stopped")
        assert ai(app, "PATCH", f"/api/effects/{slow['id']}", {"beats": 2})["success"]
        assert [e["name"] for e in client.get("/api/effects").get_json()["effects"]] == ["Slow"]

    def test_speeding_up_what_runs(self, rig):
        client, _r, app = rig
        slow = effect(client)
        client.post(f"/api/effects/{slow['id']}/start")
        try:
            assert ai(app, "POST", "/api/effects/speed", {"multiplier": 4}).get("stopped")
            assert app._fx_speed["multiplier"] == 1
            assert ai(app, "POST", "/api/effects/speed", {"multiplier": 0.5})["success"]
        finally:
            client.post("/api/effects/speed", json={"multiplier": 1})

    def test_what_already_runs_on_the_same_light_is_played_too(self, rig):
        client, _r, app = rig
        one, two = effect(client, name="Pulse", fixtures=[2]), effect(client, name="Other", fixtures=[1])
        three = effect(client, name="Colours", type="rainbow", fixtures=[2], beats=8)
        for e in (one, two):
            assert client.post(f"/api/effects/{e['id']}/start").status_code == 200
        plan = flash_guard._start_effect(app._flash_guard, {"ref": str(three["id"])}, {}, None)
        assert [[op[1]["name"] for op in job["cues"][0]["ops"]] for job in plan.jobs] == [
            ["Colours"], ["Pulse", "Colours"]]


class TestChases:
    @pytest.fixture
    def scenes(self, rig):
        client, _r, _app = rig
        return [scene(client, "Up", {1: "0,255"}), scene(client, "Down", {1: "0,0"})]

    def chase(self, hold, scenes, name="C"):
        return {"name": name, "steps": scenes, "fade_in_ms": 0, "hold_ms": hold, "run_order": "Loop"}

    def test_create(self, rig, scenes):
        _c, _r, app = rig
        assert ai(app, "POST", "/api/chases", self.chase(60, scenes)).get("stopped")
        r = ai(app, "POST", "/api/chases", self.chase(1000, scenes))
        assert r["success"], r

    def test_start_one_a_person_made(self, rig, scenes, monkeypatch):
        client, _r, app = rig
        started = []
        monkeypatch.setattr(app, "_start_chase_by_ref", lambda ref, *a, **k: started.append(ref) or {"success": True})
        chase = client.post("/api/chases", json=self.chase(60, scenes)).get_json()
        ref = chase["chase"]["id"]
        assert ai(app, "POST", f"/api/chases/{ref}/start").get("stopped") and not started

    def test_batch_and_action(self, rig, scenes):
        client, _r, app = rig
        client.post("/api/chases", json=self.chase(60, scenes, "Quick"))
        assert act(app, "start_chase", {"chase": "Quick"}).get("stopped")


def cue_list(client, cues, name="Show"):
    r = client.post("/api/cue_lists", json={"name": name, "cues": cues})
    assert r.status_code == 200, r.get_json()
    return r.get_json()["cue_list"]


BLINK = [{"at_ms": 100 * i, "action": "adjust_brightness", "parameters": {"value": "100%" if i % 2 else "0"}}
         for i in range(20)]


class TestTimelines:
    def test_create_with_blinking_cues(self, rig):
        client, _r, app = rig
        r = ai(app, "POST", "/api/cue_lists", {"name": "Blink", "cues": BLINK})
        assert r.get("stopped") and "more than 3 times" in r["error"]
        assert client.get("/api/cue_lists").get_json()["cue_lists"] == []
        slow = [{**c, "at_ms": c["at_ms"] * 10} for c in BLINK]
        assert ai(app, "POST", "/api/cue_lists", {"name": "Slow", "cues": slow})["success"]

    def test_the_busy_part_is_found_wherever_it_is(self, rig):
        _c, _r, app = rig
        late = [{"at_ms": 0, "action": "blackout"}, *({**c, "at_ms": c["at_ms"] + 300_000} for c in BLINK)]
        assert ai(app, "POST", "/api/cue_lists", {"name": "Late", "cues": late}).get("stopped")

    def test_a_fast_strobe_cue(self, rig):
        _c, _r, app = rig
        cues = [{"at_ms": 60_000, "action": "strobe", "parameters": FAST}]
        assert ai(app, "POST", "/api/cue_lists", {"name": "S", "cues": cues}).get("stopped")

    def test_go_on_one_a_person_made(self, rig):
        client, _r, app = rig
        cl = cue_list(client, BLINK)
        assert ai(app, "POST", f"/api/cue_lists/{cl['id']}/go").get("stopped")
        assert not app._active_cue_lists
        assert ai(app, "PATCH", f"/api/cue_lists/{cl['id']}", {"description": "x"})["success"]

    def test_music_flashes_cannot_be_stored(self, rig):
        _c, _r, app = rig
        cues = [{"at_ms": 0, "action": "audio_react", "parameters": {"effect": "flash"}}]
        assert ai(app, "POST", "/api/cue_lists", {"name": "M", "cues": cues}).get("stopped")


class TestCueStacks:
    def stack(self, follow):
        return {"name": "S", "cues": [
            {"number": n + 1, "look": {"values": {"1": 255 * (n % 2)}}, "fade_ms": 0,
             **({"follow_ms": follow} if n < 11 else {})} for n in range(12)]}

    def test_cues_that_follow_by_themselves(self, rig):
        client, _r, app = rig
        assert ai(app, "POST", "/api/cue_stacks", self.stack(100)).get("stopped")
        assert ai(app, "POST", "/api/cue_stacks", self.stack(1000))["success"]
        made = client.post("/api/cue_stacks", json={**self.stack(100), "name": "Fast"}).get_json()["cue_stack"]
        assert ai(app, "POST", f"/api/cue_stacks/{made['id']}/go").get("stopped")
        assert app._stack_rt["cue_id"] is None

    def test_a_cues_own_audio_react(self, rig, monkeypatch):
        client, _r, app = rig
        monkeypatch.setattr(app, "_audio_capture_on", lambda: True)

        def stack(name, settings, **cue):
            return {"name": name, "cues": [{"number": 1, "look": {"values": {"1": 255}},
                                            "audio_react": settings, **cue}]}
        flash, vibrate = {"effect": "flash"}, {"effect": "flash", "decay_style": "vibrate"}
        assert ai(app, "POST", "/api/cue_stacks", stack("A", vibrate)).get("stopped")
        assert ai(app, "POST", "/api/cue_stacks", stack("A", flash)).get("stopped")
        assert ai(app, "POST", "/api/cue_stacks", stack("A", {"effect": "amplitude"}))["success"]
        ids = [client.post("/api/cue_stacks", json=stack(n, s)).get_json()["cue_stack"]["id"]
               for n, s in (("B", vibrate), ("C", flash))]
        assert ai(app, "POST", f"/api/cue_stacks/{ids[0]}/go").get("stopped") and not app._audio_react
        assert ai(app, "POST", f"/api/cue_stacks/{ids[1]}/go")["success"]
        assert app._audio_react["min_gap_ms"] > 333         # held while it runs
        app._stop_audio_react(restore=False)

    def test_a_timeline_cue_has_its_own_effects_too(self, rig):
        client, _r, app = rig
        cl = cue_list(client, [{"at_ms": 0, "action": "adjust_brightness", "parameters": {"value": "50%"}}])
        fast = effect(client, name="Fast", beats=0.25)
        body = {"name": "T", "cues": [{"number": 1, "look": {"cue_list": str(cl["id"])},
                                       "effects_start": [str(fast["id"])]}]}
        assert ai(app, "POST", "/api/cue_stacks", body).get("stopped")
        made = client.post("/api/cue_stacks", json=body).get_json()["cue_stack"]
        assert ai(app, "POST", f"/api/cue_stacks/{made['id']}/go").get("stopped") and not app._fx_running


class TestAudio:
    def test_vibrate_is_stopped(self, rig):
        _c, _r, app = rig
        r = ai(app, "POST", "/api/audio/enable", {"effect": "flash", "decay_style": "vibrate", "vibrate_hz": 9})
        assert r.get("stopped") and "9 Hz" in r["error"]

    def test_chats_flash_keeps_its_distance(self, rig, monkeypatch):
        client, _r, app = rig
        monkeypatch.setattr(app, "_audio_capture_on", lambda: True)      # CI has no audio input
        settings = {"effect": "flash", "react_to": "any"}
        assert act(app, "audio_react", settings)["success"]
        assert app._audio_react["min_gap_ms"] == pytest.approx(333.3, abs=0.1)
        app._stop_audio_react(restore=False)
        client.post("/api/action", json={"action": "audio_react", "parameters": settings})
        assert app._audio_react["min_gap_ms"] == 0
        app._stop_audio_react(restore=False)


class TestGoingDark:
    def test_blackouts_always_run(self, rig):
        _c, recorded, app = rig
        for _ in range(12):
            recorded.clear()
            assert ai(app, "POST", "/api/blackout", {})["success"]
            assert "CH|1|0" in recorded

    def test_but_light_stays_down_after_a_run_of_them(self, rig):
        client, _r, app = rig
        for _ in range(4):
            ai(app, "POST", "/api/blackout", {})
        r = ai(app, "POST", "/api/channel", level(255))
        assert r.get("stopped") and "gone dark" in r["error"]
        assert ai(app, "POST", "/api/channel", level(0))["success"]
        assert act(app, "adjust_brightness", {"value": "100%"}).get("stopped")
        assert act(app, "fade", {"target": "0", "duration": 0})["success"]
        assert act(app, "strobe", {"rate": "off"})["success"]
        r = client.post("/api/action", json={"action": "adjust_brightness", "parameters": {"value": "100%"}})
        assert r.get_json()["success"]

    def test_grand_master(self, rig):
        _c, _r, app = rig

        def to(pct):
            return ai(app, "POST", "/api/grand_master", {"percent": pct})
        try:
            assert [to(p)["success"] for p in (50, 60, 40, 70)] == [True] * 4
            assert to(80).get("stopped")
            assert to(10)["success"] and to(0)["success"]
        finally:
            app._set_grand_master(255) if hasattr(app, "_set_grand_master") else None
            app._grand_master_level = 255

    def test_a_blackout_in_a_stopped_batch_still_runs(self, rig):
        _c, recorded, app = rig
        r = ai(app, "POST", "/api/batch", {"actions": [
            {"action": "strobe", "parameters": FAST}, {"action": "blackout"}]})
        assert r.get("stopped") and "except the blackout" in r["error"]
        assert "CH|1|0" in recorded and app._flash_strobe["hz"] in (0, 0.0)

    def test_what_cannot_be_read_is_not_run_but_the_blackout_is(self, rig, monkeypatch):
        _c, recorded, app = rig
        monkeypatch.setattr(app._flash_guard, "resolver", lambda *a: 1 / 0)
        r = ai(app, "POST", "/api/batch", {"actions": [
            {"action": "adjust_color", "parameters": {"color": "red"}}, {"action": "blackout"}]})
        assert r.get("stopped") and "couldn't be checked" in r["error"] and "CH|1|0" in recorded
        recorded.clear()
        assert act(app, "blackout")["success"] and "CH|1|0" in recorded

    def test_a_persons_blackout_during_the_check_wins(self, rig, monkeypatch):
        client, _r, app = rig
        slow = effect(client)
        real = app._run_blocking

        def checked(fn, *args, **kwargs):
            out = real(fn, *args, **kwargs)
            if fn is flash_limits.simulate:
                app._do_blackout()
            return out
        monkeypatch.setattr(app, "_run_blocking", checked)
        r = ai(app, "POST", f"/api/effects/{slow['id']}/start")
        assert r.get("stopped") and "blackout came in" in r["error"] and not app._fx_running


class TestBatch:
    def test_blinking_steps(self, rig):
        _c, recorded, app = rig
        steps = [{"action": "adjust_brightness", "parameters": {"value": "100%" if i % 2 else "0"}} for i in range(16)]
        assert ai(app, "POST", "/api/batch", {"actions": steps}).get("stopped")
        assert recorded == []

    def test_an_ordinary_one_runs(self, rig):
        _c, recorded, app = rig
        r = ai(app, "POST", "/api/batch", {"actions": [
            {"action": "adjust_color", "parameters": {"color": "red"}},
            {"action": "adjust_brightness", "parameters": {"value": "80%"}}]})
        assert r["success"], r
        assert recorded

    def order(self, rig, monkeypatch):
        """The writes and blackouts in the order they reach the rig."""
        _c, _r, app = rig
        seen, dark, write = [], app._do_blackout, app.set_channel_values
        monkeypatch.setattr(app, "_do_blackout", lambda *a, **k: seen.append("blackout") or dark(*a, **k))

        def writes(pairs):
            pairs = list(pairs)
            ok = write(pairs)
            if ok and any(v for _ch, v in pairs):
                seen.append("light")
            return ok
        monkeypatch.setattr(app, "set_channel_values", writes)
        monkeypatch.setattr(app, "fade_brightness_live", lambda *a, **k: seen.append("fade") or {"success": True})
        return app, seen

    RED = {"action": "adjust_color", "parameters": {"color": "red"}}
    DARK = {"action": "blackout"}

    def test_it_runs_as_it_was_written(self, rig, monkeypatch):
        app, seen = self.order(rig, monkeypatch)
        assert ai(app, "POST", "/api/batch", {"actions": [self.RED, self.DARK]})["success"]
        assert seen == ["light", "blackout"]

    def test_a_fade_out_before_a_blackout_keeps_its_time(self, rig, monkeypatch):
        app, seen = self.order(rig, monkeypatch)
        fade = {"action": "fade", "parameters": {"target": "0", "duration": 3}}
        monkeypatch.setattr(app._flash_guard, "_simulate", lambda *a: pytest.fail("nothing here can flash"))
        assert ai(app, "POST", "/api/batch", {"actions": [fade, self.DARK]})["success"]
        assert seen == ["fade", "blackout"]

    def test_one_it_opens_with_does_not_wait_for_the_check(self, rig, monkeypatch):
        app, seen = self.order(rig, monkeypatch)
        monkeypatch.setattr(app._flash_guard, "_simulate", lambda *a: seen.append("check"))
        assert ai(app, "POST", "/api/batch", {"actions": [self.DARK, self.RED]})["success"]
        assert seen == ["blackout", "check", "blackout", "light"]

    def test_stopped_the_blackout_at_its_end_still_runs(self, rig, monkeypatch):
        app, seen = self.order(rig, monkeypatch)
        r = ai(app, "POST", "/api/batch", {"actions": [self.RED, {"action": "strobe", "parameters": FAST}, self.DARK]})
        assert r.get("stopped") and "Not carried out, except the blackout" in r["error"]
        assert seen == ["blackout"]

    @pytest.mark.parametrize("on_error", [True, False])
    def test_stopped_part_way_it_still_ends_dark(self, rig, monkeypatch, on_error):
        app, seen = self.order(rig, monkeypatch)
        for i in range(6):
            assert ai(app, "POST", "/api/channel", level(0 if i % 2 else 255))["success"]
        seen.clear()
        up = {"action": "adjust_brightness", "parameters": {"value": "100%"}}
        r = ai(app, "POST", "/api/batch", {"actions": [
            {"action": "strobe", "parameters": {"rate": "off"}}, up, self.DARK], "stop_on_error": on_error})
        assert r.get("stopped") and r["part_way"] and "Stopped part-way, except the blackout" in r["error"]
        assert seen[-1] == "blackout" and seen.count("blackout") == 1


class TestNothingIsStoppedHalfWay:
    """A request that starts something is stopped before it begins or not at all."""

    def flip(self, app, times=6):
        for i in range(times):
            assert ai(app, "POST", "/api/channel", level(0 if i % 2 else 255))["success"]

    def stack(self, client, values, **cue):
        body = {"name": "S", "cues": [{"number": 1, "look": {"values": values}, **cue}]}
        return client.post("/api/cue_stacks", json=body).get_json()["cue_stack"]["id"]

    def test_go_to_a_look_that_is_one_flash_too_many(self, rig):
        client, _r, app = rig
        sid = self.stack(client, {"1": 255})
        self.flip(app)
        before = dict(app._stack_rt)
        r = ai(app, "POST", f"/api/cue_stacks/{sid}/go")
        assert r.get("stopped") and "Not carried out" in r["error"]
        assert app._stack_rt == before

    def test_go_that_puts_back_what_an_effect_covered(self, rig):
        client, _r, app = rig
        slow = effect(client, beats=4)
        sid = self.stack(client, {"1": 0}, effects_stop="all")
        client.post(f"/api/effects/{slow['id']}/start")
        self.flip(app)
        app._fx_base = dict.fromkeys(app._fx_running[slow["id"]]["channels"], 255)
        r = ai(app, "POST", f"/api/cue_stacks/{sid}/go")
        assert r.get("success") and not r.get("stopped"), r
        assert app._stack_rt["cue_id"] and not app._fx_running

    def test_go_counts_towards_the_next_write(self, rig):
        client, _r, app = rig
        sid = self.stack(client, {"1": 255})
        self.flip(app, 4)
        assert ai(app, "POST", f"/api/cue_stacks/{sid}/go")["success"]
        assert ai(app, "POST", "/api/channel", level(0))["success"]
        assert ai(app, "POST", "/api/channel", level(255)).get("stopped")

    def test_lights_set_in_turn(self, rig):
        _c, _r, app = rig
        out = [ai(app, "POST", "/api/channel", level(v, fixture=f, channel=0))
               for f in (1, 2, 1, 2) for v in (255, 0)]
        assert [bool(r.get("stopped")) for r in out[:7]] == [False] * 6 + [True]
        assert "going in turn" in out[6]["error"]


class TestPersonsShowIsLeftAlone:
    def test_a_stopped_call_changes_nothing_that_runs(self, rig):
        client, _r, app = rig
        mine = effect(client, name="Mine", beats=0.25)
        client.post(f"/api/effects/{mine['id']}/start")
        run = app._fx_running[mine["id"]]
        assert act(app, "strobe", FAST).get("stopped")
        assert ai(app, "POST", f"/api/effects/{mine['id']}/start").get("stopped")
        assert app._fx_running == {mine["id"]: run}

    def test_osc_and_midi_paths_have_no_origin(self, rig):
        _c, recorded, app = rig
        for _ in range(10):
            assert app.set_channel_values([(1, 255)]) and app.set_channel_values([(1, 0)])
        assert app.execute_lighting_action({"action": "strobe", "parameters": FAST})["success"]
        app._flash_strobe_stop()
        assert len(recorded) >= 20


class TestOrigin:
    """Only code in this process can say where a command came from."""

    @pytest.mark.parametrize("headers", [
        {"lights_pi.origin": "ai"}, {"lights-pi-origin": "ai"}, {"HTTP_LIGHTS_PI_ORIGIN": "ai"}, {"X-Origin": "ai"}])
    def test_a_header_claims_nothing(self, rig, headers):
        client, _r, _app = rig
        r = client.post("/api/action", headers=headers, json={"action": "strobe", "parameters": FAST, "origin": "ai"})
        assert r.status_code == 200 and r.get_json()["success"]

    @pytest.mark.parametrize("extra", [{"origin": "local"}, {"lights_pi.origin": "local"}, {"approved": True}])
    def test_a_tool_call_cannot_shed_it(self, rig, extra):
        _c, _r, app = rig
        body = {"action": "strobe", "parameters": {**FAST, **extra}, **extra}
        assert ai(app, "POST", "/api/action", body).get("stopped")
        assert ai(app, "POST", "/api/action?origin=local", body).get("stopped")

    def test_the_mcp_server_is_local(self, mcp_flask_client, fresh_guard):
        mcp, _c, _r = mcp_flask_client
        assert fresh_guard._flash_strobe["hz"] == 0
        out = mcp.strobe(12)
        assert "stopped" not in json.dumps(out)

    def test_an_unknown_origin_gets_the_strictest_limits(self, rig):
        _c, _r, app = rig
        r = app._call_self("POST", "/api/action", {"action": "strobe", "parameters": FAST}, origin="elsewhere")
        assert r.get("stopped")

    def test_extensions_calls_are_local(self, rig):
        _c, _r, app = rig
        assert app._call_self("POST", "/api/action", {"action": "strobe", "parameters": FAST})["success"]


def test_every_route_a_tool_changes_something_through_is_listed(fresh_guard):
    """A new Chat tool must say whether it can make light flash."""
    import ast
    import inspect

    import mcp_tools
    verbs = {"_post": "POST", "_patch": "PATCH", "_delete": "DELETE", "_put": "PUT"}

    def paths(node):
        if isinstance(node, ast.Constant):
            return [node.value]
        if isinstance(node, ast.JoinedStr):
            return ["".join(v.value if isinstance(v, ast.Constant) else "1" for v in node.values)]
        if isinstance(node, ast.IfExp):
            return paths(node.body) + paths(node.orelse)
        assert isinstance(node, ast.BinOp), ast.dump(node)
        return paths(node.left)

    urls, used = fresh_guard.app.url_map.bind("x"), set()
    for n in ast.walk(ast.parse(inspect.getsource(mcp_tools))):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in verbs:
            verb = verbs[n.func.id]
            used |= {(verb, urls.match(path, verb)[0]) for path in paths(n.args[0])}
    assert len(used) > 50
    assert not used - set(flash_guard.PLANS) - flash_guard.HARMLESS
    assert not set(flash_guard.PLANS) & flash_guard.HARMLESS
    routes = {(m, r.endpoint) for r in fresh_guard.app.url_map.iter_rules() for m in r.methods}
    assert not (set(flash_guard.PLANS) | flash_guard.HARMLESS) - routes
