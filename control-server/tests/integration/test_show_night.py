"""Show-night fixes from the Nov 2026 audit (#161-#170): a complete blackout,
the blackout flag, concurrent QLC+ replies, recovery after a QLC+ loop
restart, non-blocking fade cues, safe file writes, Resume expiry, the OSC
listener and the login redirect. Runners are captured, not run."""
import asyncio
import collections
import json
import time

import pytest


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


class _Handle:
    def __init__(self, coro):
        self.coro = coro
        self.cancelled = False

    def done(self):
        return False

    def cancel(self):
        self.cancelled = True
        self.coro.close()
        return True


@pytest.fixture
def rig(flask_client, monkeypatch):
    client, recorded = flask_client
    import app as app_module
    handles = []

    def submit(coro):
        handles.append(_Handle(coro))
        return handles[-1]

    monkeypatch.setattr(app_module, "_qlc_submit", submit)
    monkeypatch.setattr(app_module, "_active_cue_lists", {})
    monkeypatch.setattr(app_module, "_active_audio_chases", {})
    monkeypatch.setattr(app_module, "_tap_runners", {})
    monkeypatch.setattr(app_module, "_fx_running", {})
    monkeypatch.setattr(app_module, "_fx_base", {})
    monkeypatch.setattr(app_module, "_fx_task", None)
    monkeypatch.setattr(app_module, "_audio_react", None)
    monkeypatch.setattr(app_module, "_audio_react_task", None)
    monkeypatch.setattr(app_module, "get_current_channel_values", lambda max_ch=None: {1: 180, 2: 200, 3: 100})
    monkeypatch.setattr(app_module, "_stack_rt", {
        "stack_id": None, "index": None, "cue_id": None, "run": 0,
        "fade": None, "following": False, "levels": {}, "overridden": set(), "blackout": False,
    })
    yield client, app_module, handles
    for h in handles:
        h.coro.close()


def _song(client):
    cl = _ok(client.post("/api/cue_lists", json={"name": "Song", "cues": [
        {"at": "0:00", "action": "fade", "parameters": {"target": 255, "duration": 1}},
        {"at": "2:00", "action": "blackout"}]}))
    return (cl.get("cue_list") or cl)["id"]


# ── #161: a full blackout stops everything that could relight the rig ──

def test_operator_blackout_pauses_running_cue_lists(rig):
    client, app_module, _ = rig
    cl_id = _song(client)
    _ok(client.post(f"/api/cue_lists/{cl_id}/go", json={"at": "0:30"}))
    assert app_module._active_cue_lists[cl_id]["clock"]["paused"] is False
    _ok(client.post("/api/blackout", json={}))
    assert app_module._active_cue_lists[cl_id]["clock"]["paused"] is True
    assert app_module._stack_rt["blackout"] is True


def test_a_cue_lists_own_blackout_cue_does_not_pause_it(rig):
    client, app_module, _ = rig
    cl_id = _song(client)
    _ok(client.post(f"/api/cue_lists/{cl_id}/go", json={"at": "0:30"}))
    result = app_module.execute_lighting_action({"action": "blackout", "parameters": {}}, from_cue_list=True)
    assert result["success"] is True
    assert app_module._active_cue_lists[cl_id]["clock"]["paused"] is False
    assert app_module._stack_rt["blackout"] is True


def test_blackout_is_a_known_action(rig):
    """A cue list's documented {"action": "blackout"} cue used to come back
    'Unknown action' and do nothing."""
    _client, app_module, _ = rig
    result = app_module.execute_lighting_action({"action": "blackout", "parameters": {}})
    assert result["success"] is True and "Unknown" not in result.get("error", "")


def test_blackout_stops_audio_react_tap_chases_and_fades(rig, monkeypatch):
    client, app_module, _ = rig
    stopped = []
    monkeypatch.setattr(app_module, "_stop_audio_react", lambda restore=True: stopped.append(("audio", restore)))
    app_module._tap_runners["7"] = {"running": True, "scene_ids": []}
    gen = app_module._fade_gen
    _ok(client.post("/api/blackout", json={}))
    assert ("audio", False) in stopped
    assert app_module._tap_runners == {}
    assert app_module._fade_gen == gen + 1


def test_a_running_fade_stops_when_the_generation_changes(rig, monkeypatch):
    _client, app_module, _ = rig
    sent = []

    async def send(commands):              # each step is one batched send
        sent.append(list(commands))

    async def sleep(_s):
        app_module._fade_gen += 1          # a blackout lands mid-fade

    monkeypatch.setattr(app_module, "_qlc_send_commands", send)

    async def run():
        monkeypatch.setattr(app_module.asyncio, "sleep", sleep)
        return await app_module._fade_brightness_async([(1, 0)], 255, 2.0, 10)

    assert asyncio.run(run()) is False
    assert len(sent) == 1                  # one step, then it noticed


# ── #162: things that light the rig end the blackout flag ──

def test_effect_start_clears_the_blackout_flag(rig):
    client, app_module, _ = rig
    _ok(client.post("/api/effects", json={"name": "Wave", "type": "dimmer_wave", "fixtures": [1]}))
    _ok(client.post("/api/blackout", json={}))
    assert app_module._stack_rt["blackout"] is True
    _ok(client.post("/api/effects/wave/start"))
    assert app_module._stack_rt["blackout"] is False


def test_tap_runner_start_clears_the_blackout_flag(rig, monkeypatch):
    _client, app_module, _ = rig
    monkeypatch.setattr(app_module, "_scene_channel_commands", lambda sid: ["CH|1|255"])
    app_module._stack_rt["blackout"] = True
    assert app_module._start_tap_runner("7", [1, 2], 500) is True
    assert app_module._stack_rt["blackout"] is False
    assert "task" in app_module._tap_runners["7"]


# ── #164: concurrent requests for the same reply marker ──

def test_two_waiters_on_one_marker_both_get_replies(monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, "MOCK_DMX", False)
    monkeypatch.setattr(app_module, "_qlc_pending_responses", {})

    class _WS:
        def __init__(self):
            self.sent = []

        async def send(self, cmd):
            self.sent.append(cmd)

    ws = _WS()

    async def ensure():
        return ws

    monkeypatch.setattr(app_module, "_ensure_qlc_ws", ensure)

    async def run():
        app_module._qlc_ws_lock = asyncio.Lock()
        a = asyncio.create_task(app_module._qlc_request_reply("QLC+API|getChannelsValues|1|1|8", "getChannelsValues"))
        b = asyncio.create_task(app_module._qlc_request_reply("QLC+API|getChannelsValues|1|1|16", "getChannelsValues"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        waiters = app_module._qlc_pending_responses["getChannelsValues"]
        assert isinstance(waiters, collections.deque) and len(waiters) == 2
        # QLC+ answers in order; the reader hands each reply to the oldest waiter.
        for reply in ("QLC+API|getChannelsValues|first", "QLC+API|getChannelsValues|second"):
            for key, ws_waiters in list(app_module._qlc_pending_responses.items()):
                if key in reply:
                    while ws_waiters:
                        fut = ws_waiters.popleft()
                        if not fut.done():
                            fut.set_result(reply)
                            break
        return await a, await b

    first, second = asyncio.run(run())
    assert first.endswith("first") and second.endswith("second")
    assert app_module._qlc_pending_responses == {}


# ── #166: after a QLC+ loop restart ──

def test_tasks_on_an_abandoned_loop_count_as_done(monkeypatch):
    import app as app_module
    old, new = object(), object()
    monkeypatch.setattr(app_module, "_qlc_loop", old)
    handle = app_module._LoopTask(old)
    assert handle.done() is False
    monkeypatch.setattr(app_module, "_qlc_loop", new)
    assert handle.done() is True


def test_forget_loop_work_clears_registries_and_restarts_effects(rig, monkeypatch):
    _client, app_module, handles = rig
    app_module._active_cue_lists[4] = {"clock": {}}
    app_module._tap_runners["7"] = {"running": True}
    app_module._active_audio_chases["9"] = {"task": None}
    app_module._fx_running[1] = {"channels": set()}
    ensured = []
    monkeypatch.setattr(app_module, "_fx_ensure_task", lambda: ensured.append(1))
    app_module._forget_loop_work()
    assert app_module._active_cue_lists == {} and app_module._tap_runners == {}
    assert app_module._active_audio_chases == {}
    assert ensured == [1]


def test_stopping_a_list_before_its_runner_starts_drops_it(rig):
    client, app_module, _ = rig
    cl_id = _song(client)
    _ok(client.post(f"/api/cue_lists/{cl_id}/go", json={}))
    assert cl_id in app_module._active_cue_lists
    assert app_module._stop_cue_list(cl_id) is True
    assert cl_id not in app_module._active_cue_lists


# ── #167: fade cues don't block; durations are capped ──

def test_fade_cue_from_a_cue_list_does_not_wait(rig, monkeypatch):
    _client, app_module, handles = rig

    def boom(*_a, **_k):
        raise AssertionError("a cue list's fade must not wait on the loop")

    monkeypatch.setattr(app_module, "_qlc_run", boom)
    result = app_module.execute_lighting_action(
        {"action": "fade", "parameters": {"target": 0, "duration": 10}}, from_cue_list=True)
    assert result["success"] is True
    assert handles and handles[-1].coro.cr_code.co_name == "_fade_brightness_async"


def test_fade_duration_is_capped(rig):
    _client, app_module, handles = rig
    result = app_module.fade_brightness_live(0, 10 ** 9, wait=False)
    assert f"over {app_module.FADE_MAX_S}s" in result["output"]


# ── #168: atomic writes, unreadable files moved aside ──

def test_atomic_write_replaces_whole_file(tmp_path):
    import app as app_module
    target = tmp_path / "x.json"
    target.write_text('{"old": true}')
    app_module._atomic_write_text(target, '{"new": true}')
    assert json.loads(target.read_text()) == {"new": True}
    assert [p.name for p in tmp_path.iterdir()] == ["x.json"]      # no temp file left


def test_unreadable_cue_stacks_file_is_kept_aside(rig):
    _client, app_module, _ = rig
    app_module.CUE_STACKS_FILE.write_text('{"next_id": 3, "stacks": [{"id": 1')   # torn by a power cut
    assert app_module._load_cue_stacks()["stacks"] == []
    kept = list(app_module.CUE_STACKS_FILE.parent.glob(app_module.CUE_STACKS_FILE.name + ".corrupt-*"))
    assert len(kept) == 1 and kept[0].read_text().startswith('{"next_id": 3')


# ── #169: Resume expires; OSC listener keeps going ──

def test_resume_offer_expires(rig, monkeypatch):
    _client, app_module, _ = rig
    plan = {"saved_at": time.time(), "age_s": 0, "blackout": False, "stack": None,
            "effects": [{"id": 1, "name": "Wave"}], "cue_lists": []}
    monkeypatch.setattr(app_module, "_show_resume", {"plan": plan, "handled": False, "state": None,
                                                     "result": None, "offered_at": time.monotonic()})
    assert app_module._show_resume_public()["pending"] is True
    app_module._show_resume["offered_at"] = time.monotonic() - app_module.show_state.MAX_AGE_S - 1
    assert app_module._show_resume_public()["pending"] is False
    assert app_module._show_resume_apply()["success"] is False


def test_osc_listener_survives_a_socket_error(monkeypatch):
    import osc_backend
    monkeypatch.setattr(osc_backend.time, "sleep", lambda _s: None)
    # The fake socket's descriptor is a made-up number. A real select() on it
    # asks about whatever this process has open there: nothing more is waiting.
    monkeypatch.setattr(osc_backend.select, "select", lambda r, _w, _x, _t=None: ([], [], []))
    events = [OSError("network changed"), (b"/x", ("1.2.3.4", 9)), "close"]
    handled = []

    class _Sock:
        closed = False

        def recvfrom(self, _n):
            ev = events.pop(0)
            if ev == "close":
                self.closed = True
                raise OSError("closed")
            if isinstance(ev, Exception):
                raise ev
            return ev

        def fileno(self):
            return -1 if self.closed else 5

    class _Server:
        socket = _Sock()
        max_packet_size = 8192

        def finish_request(self, request, client):
            handled.append(request[0])

    osc_backend._serve(_Server())
    assert handled == [b"/x"]


# ── #170: login sends show mode back to show mode ──

def test_safe_next_only_allows_local_paths():
    import app as app_module
    assert app_module._safe_next("/show") == "/show"
    for bad in ("//evil.example", "https://evil.example", "show", "/\\evil", "", None, "javascript:x"):
        assert app_module._safe_next(bad) == "/"


def test_login_redirects_back_to_show(flask_client, monkeypatch):
    client, _ = flask_client
    import app as app_module
    monkeypatch.setattr(app_module, "LIGHTS_PASSWORD", "pw")
    monkeypatch.setattr(app_module, "_LOGIN_ATTEMPTS", {})
    r = client.get("/show")
    assert r.status_code == 302 and r.headers["Location"].endswith("/login?next=/show")
    assert 'name="next" value="/show"' in client.get("/login?next=/show").get_data(as_text=True)
    r = client.post("/login", data={"password": "pw", "next": "/show"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/show")
