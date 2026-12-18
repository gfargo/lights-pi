"""#142 through the routes: GO from a point, pause, resume, seek, and the
OSC external clock. The runner is captured, not run: these check the clock
the routes hand it."""
import pytest


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


class _Handle:
    def __init__(self, coro):
        self.coro = coro
        self.cancelled = False

    def cancel(self):
        self.cancelled = True
        self.coro.close()


@pytest.fixture
def rig(flask_client, monkeypatch):
    client, _ = flask_client
    import app as app_module
    handles = []

    def submit(coro):
        handles.append(_Handle(coro))
        return handles[-1]

    monkeypatch.setattr(app_module, "_qlc_submit", submit)
    monkeypatch.setattr(app_module, "_active_cue_lists", {})
    cl = _ok(client.post("/api/cue_lists", json={"name": "Song", "cues": [
        {"at": "0:00", "action": "blackout"}, {"at": "2:00", "action": "blackout"},
        {"at": "3:00", "action": "blackout"}]}))
    cl_id = (cl.get("cue_list") or cl)["id"]
    yield client, app_module, cl_id, handles
    for h in handles:
        if not h.cancelled:
            h.coro.close()


def _clock(app_module, cl_id):
    return app_module._active_cue_lists[cl_id]["clock"]


def test_go_from_a_point(rig):
    client, app_module, cl_id, _ = rig
    body = _ok(client.post(f"/api/cue_lists/{cl_id}/go", json={"at": "2:30"}))
    assert body["at_ms"] == 150_000
    assert _clock(app_module, cl_id)["pos_ms"] == 150_000
    _ok(client.post(f"/api/cue_lists/{cl_id}/go?at_ms=1000"))
    assert _clock(app_module, cl_id)["pos_ms"] == 1000
    assert client.post(f"/api/cue_lists/{cl_id}/go", json={"at": "soon"}).status_code == 400


def test_go_answers_with_its_clock(rig):
    """The browser starts the song from the clock in Go's answer."""
    client, _, cl_id, _ = rig
    rt = _ok(client.post(f"/api/cue_lists/{cl_id}/go", json={"at_ms": 30_000}))["runtime"]
    assert rt["running"] and not rt["paused"]
    assert 30_000 <= rt["elapsed_ms"] < 31_000


def test_pause_resume_seek(rig):
    client, app_module, cl_id, handles = rig
    assert client.post(f"/api/cue_lists/{cl_id}/pause").status_code == 409     # not running
    _ok(client.post(f"/api/cue_lists/{cl_id}/go", json={"at_ms": 60_000}))
    paused = _ok(client.post(f"/api/cue_lists/{cl_id}/pause"))["runtime"]
    assert paused["paused"] and paused["running"] and paused["elapsed_ms"] >= 60_000
    gen = _clock(app_module, cl_id)["gen"]

    listed = _ok(client.get("/api/cue_lists/active"))["active"][0]
    assert listed["paused"] and listed["elapsed_ms"] == paused["elapsed_ms"]

    resumed = _ok(client.post(f"/api/cue_lists/{cl_id}/resume"))["runtime"]
    assert not resumed["paused"] and _clock(app_module, cl_id)["gen"] == gen + 1

    seek = _ok(client.post(f"/api/cue_lists/{cl_id}/seek", json={"at": "2:50"}))["runtime"]
    assert 170_000 <= seek["elapsed_ms"] < 171_000
    assert client.post(f"/api/cue_lists/{cl_id}/seek", json={}).status_code == 400
    assert len(handles) == 1                         # transport never restarts the run


def test_osc_external_clock_starts_follows_and_jumps(rig):
    client, app_module, cl_id, handles = rig
    actions = app_module._OscActions()
    actions.cue_list_time("song", 30.0)               # by slug: starts following
    entry = app_module._active_cue_lists[cl_id]
    assert entry["external"] and _clock(app_module, cl_id)["pos_ms"] == 30_000 and len(handles) == 1
    gen = _clock(app_module, cl_id)["gen"]
    actions.cue_list_time(str(cl_id), 30.1)          # drift: no jump
    assert _clock(app_module, cl_id)["gen"] == gen
    actions.cue_list_time(str(cl_id), 170.0)         # scrub: a jump
    assert _clock(app_module, cl_id)["gen"] == gen + 1 and _clock(app_module, cl_id)["pos_ms"] == 170_000

    actions.cue_pause(None)                           # no name: whatever's playing
    assert _clock(app_module, cl_id)["paused"]
    actions.cue_resume(None)
    assert not _clock(app_module, cl_id)["paused"]
    assert entry["external"] is False                 # a hand on the transport takes over


def test_time_route_follows_like_osc(rig):
    client, app_module, cl_id, handles = rig
    body = _ok(client.post("/api/cue_lists/Song/time", json={"seconds": 30.0}))
    assert body["state"] == "started" and body["runtime"]["external"] and len(handles) == 1
    assert _ok(client.post(f"/api/cue_lists/{cl_id}/time", json={"seconds": 30.1}))["state"] == "following"
    assert _ok(client.post(f"/api/cue_lists/{cl_id}/time", json={"seconds": 170}))["state"] == "jumped"
    assert _clock(app_module, cl_id)["pos_ms"] == 170_000


def test_time_route_is_held_by_a_blackout(rig):
    client, app_module, cl_id, _handles = rig
    _ok(client.post(f"/api/cue_lists/{cl_id}/time", json={"seconds": 30.0}))
    app_module._do_blackout()
    try:
        body = _ok(client.post(f"/api/cue_lists/{cl_id}/time", json={"seconds": 31.0}))
        assert body["state"] == "held" and body["runtime"]["held"] and body["runtime"]["paused"]
        _ok(client.post(f"/api/cue_lists/{cl_id}/resume"))
        body = _ok(client.post(f"/api/cue_lists/{cl_id}/time", json={"seconds": 32.0}))
        assert body["state"] in ("following", "jumped") and not body["runtime"]["held"]
    finally:
        app_module._stop_cue_list(cl_id)


@pytest.mark.parametrize("seconds", [None, "30", True, -1, 1e9, float("nan")])
def test_time_route_wants_a_time(rig, seconds):
    client, _app_module, cl_id, handles = rig
    _ok(client.post(f"/api/cue_lists/{cl_id}/time", json={"seconds": seconds}), 400)
    assert handles == []


def test_time_route_unknown_list(rig):
    client, *_ = rig
    _ok(client.post("/api/cue_lists/nope/time", json={"seconds": 1}), 404)
