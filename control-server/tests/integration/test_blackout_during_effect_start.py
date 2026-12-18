"""A full blackout that lands while an effect is being started wins.

Starting one waits twice: on the thread pool for Chat's flash limit, and on
QLC+ for the levels underneath. It used to carry on after either, and light
the rig again.
"""
import asyncio

import flash_guard
import flash_limits
import pytest

from tests.integration.test_flash_limit_routes import ai, effect


@pytest.fixture
def rig(flask_client, monkeypatch):
    import app as app_module
    client, _recorded = flask_client
    monkeypatch.setattr(app_module, "_flash_guard", flash_guard.Guard(app_module))
    monkeypatch.setattr(app_module, "get_current_channel_values", lambda *a, **k: {1: 200})
    monkeypatch.setattr(app_module, "_qlc_submit", lambda coro: coro.close())
    monkeypatch.setattr(app_module, "_fx_running", {})
    monkeypatch.setattr(app_module, "_fx_base", {})
    yield client, app_module
    app_module._do_blackout()


def black_out_in(app_module, monkeypatch, where, blackout=None, at=1):
    """Black out during the *at*th wait of that kind. Returns the waits seen."""
    blackout = blackout or app_module._do_blackout
    waits = []

    def waited():
        waits.append(where)
        if len(waits) == at:
            blackout()

    if where == "read":
        def read(*_a, **_k):
            waited()
            return {1: 200}
        monkeypatch.setattr(app_module, "get_current_channel_values", read)
    else:
        # As the thread pool does: the answer is there, and others ran meanwhile.
        real = app_module._run_blocking

        def run(fn, *args, **kwargs):
            out = real(fn, *args, **kwargs)
            if fn is flash_limits.cycles_limit:
                waited()
            return out
        monkeypatch.setattr(app_module, "_run_blocking", run)
    return waits


def stays_dark(app_module):
    assert app_module._fx_running == {} and app_module._fx_base == {}
    assert app_module._stack_rt["blackout"] is True


def audio(client, **kw):
    return effect(client, speed={"mode": "audio", "bpm": 60}, fixtures=[1], **kw)


# A person's start has no limit to work out, so it only waits for the read.
STARTS = [("limit", True), ("read", True), ("read", False)]


def post(rig, by_ai, path, body):
    client, app_module = rig
    return ai(app_module, "POST", path, body) if by_ai else client.post(path, json=body).get_json()


@pytest.mark.parametrize("where,by_ai", STARTS)
class TestStart:
    def test_the_route(self, rig, monkeypatch, where, by_ai):
        e = audio(rig[0])
        waits = black_out_in(rig[1], monkeypatch, where)
        r = post(rig, by_ai, f"/api/effects/{e['id']}/start", {})
        assert len(waits) == 1
        assert r["success"] is False and "blackout" in r["error"]
        stays_dark(rig[1])
        assert post(rig, by_ai, f"/api/effects/{e['id']}/start", {})["success"]       # asked again: it starts
        assert e["id"] in rig[1]._fx_running and rig[1]._stack_rt["blackout"] is False

    def test_an_action(self, rig, monkeypatch, where, by_ai):
        e = audio(rig[0])
        black_out_in(rig[1], monkeypatch, where)
        r = post(rig, by_ai, "/api/action", {"action": "start_effect", "parameters": {"effect": e["name"]}})
        assert r["success"] is False and "blackout" in r["error"]
        stays_dark(rig[1])

    def test_one_that_was_running(self, rig, monkeypatch, where, by_ai):
        e = audio(rig[0])
        path = f"/api/effects/{e['id']}/start"
        assert post(rig, by_ai, path, {})["success"]
        if where == "read":
            rig[1]._fx_base.clear()             # so that it reads again
        rig[1]._flash_guard.cycle_limits.clear()
        black_out_in(rig[1], monkeypatch, where)
        assert post(rig, by_ai, path, {})["success"] is False
        stays_dark(rig[1])


@pytest.mark.parametrize("by_ai", [True, False])
def test_the_status_says_conflict(rig, monkeypatch, by_ai):
    e = audio(rig[0])
    black_out_in(rig[1], monkeypatch, "read")
    r = rig[1]._call_self("POST", f"/api/effects/{e['id']}/start", {}, with_status=True,
                          origin=flash_limits.AI if by_ai else flash_limits.LOCAL)
    assert r["status_code"] == 409


def test_saved_but_not_started(rig, monkeypatch):
    client, app_module = rig
    black_out_in(app_module, monkeypatch, "read")
    r = client.post("/api/effects", json={"name": "New", "type": "dimmer_pulse", "fixtures": [1],
                                          "speed": {"mode": "audio"}, "start": True})
    assert r.status_code == 409 and r.get_json()["effect"]["name"] == "New"
    stays_dark(app_module)


def test_an_edit_is_saved_and_the_effect_stays_off(rig, monkeypatch):
    client, app_module = rig
    e = audio(client)
    client.post(f"/api/effects/{e['id']}/start", json={})
    app_module._fx_base.clear()
    black_out_in(app_module, monkeypatch, "read")
    r = client.patch(f"/api/effects/{e['id']}", json={"beats": 4}).get_json()
    assert r["success"] and r["effect"]["beats"] == 4 and r["effect"]["running"] is False
    stays_dark(app_module)


def test_a_group_blackout_leaves_a_start_alone(rig, monkeypatch):
    client, app_module = rig
    app_module._save_groups({"Back": {"fixtures": [2]}})
    e = audio(client)
    black_out_in(app_module, monkeypatch, "read", lambda: app_module._do_blackout(["Back"]))
    assert client.post(f"/api/effects/{e['id']}/start", json={}).get_json()["success"]


def two(client):
    return audio(client), audio(client, name="Second")


def test_a_cue_stack_go_starts_none_of_its_effects(rig, monkeypatch):
    client, app_module = rig
    effects_start = [e["name"] for e in two(client)]
    stack = client.post("/api/cue_stacks", json={"name": "S", "cues": [
        {"number": 1, "look": {"values": {"1": 100}}, "effects_start": effects_start}]}).get_json()["cue_stack"]
    waits = black_out_in(app_module, monkeypatch, "read")
    began = []
    monkeypatch.setattr(app_module, "_fx_share_limits", lambda: began.append(dict(app_module._fx_running)))
    r = client.post(f"/api/cue_stacks/{stack['id']}/go", json={})
    assert r.status_code == 200 and len(waits) == 1
    assert not any(began)                       # the second didn't light up for a moment either
    stays_dark(app_module)


class TestTimeline:
    def run(self, app_module, names):
        """Play a timeline whose cues are all due: the player queues them
        all before the first one runs."""
        queued = []
        cues = [{"at_ms": 0, "action": "start_effect", "parameters": {"effect": n}} for n in names]
        with pytest.MonkeyPatch.context() as m:
            m.setattr(app_module, "_call_on_hub_in_order", lambda _lane, *call: queued.append(call))
            asyncio.run(app_module._run_cue_list_async(7, cues))
        assert len(queued) == len(names)
        for fn, *args in queued:
            fn(*args)

    def test_neither_the_cue_nor_those_behind_it_start(self, rig, monkeypatch, capsys):
        client, app_module = rig
        names = [e["name"] for e in two(client)]
        black_out_in(app_module, monkeypatch, "read")
        self.run(app_module, names)
        stays_dark(app_module)
        # The first is refused part-way; the one queued behind it is dropped
        # before it runs (test_blackout_queued_cues.py).
        assert capsys.readouterr().out.count("a blackout came in first") == 1
        self.run(app_module, names)             # cues after it, once the timeline goes on
        assert len(app_module._fx_running) == 2

    def test_its_own_blackout_cue_is_part_of_the_show(self, rig, monkeypatch):
        client, app_module = rig
        names = [e["name"] for e in two(client)]

        def own():
            app_module.execute_lighting_action({"action": "blackout", "parameters": {}}, from_cue_list=True)
        black_out_in(app_module, monkeypatch, "read", own)
        self.run(app_module, names)
        assert len(app_module._fx_running) == 2 and app_module._stack_rt["blackout"] is False


def test_resuming_after_a_restart(rig, monkeypatch):
    client, app_module = rig
    plan = {"effects": [{"id": e["id"], "name": e["name"]} for e in two(client)], "cue_lists": []}
    monkeypatch.setattr(app_module, "_show_resume", {"plan": plan, "handled": False, "result": None})
    black_out_in(app_module, monkeypatch, "read")
    r = client.post("/api/show/resume", json={}).get_json()
    assert r["success"] is False and r["result"]["effects"] == [] and len(r["result"]["errors"]) == 2
    stays_dark(app_module)
