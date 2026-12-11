"""A blackout that reaches the lights, or says it didn't.

- A blackout whose write never reached QLC+ answers 502 and leaves the
  BLACKOUT flag alone.
- A full blackout stops the chases the server started inside QLC+; a group
  blackout doesn't.

QLC+'s setFunctionStatus is replaced by a recorder; tap runners are captured,
not run."""
import pytest


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


class _Handle:
    def __init__(self, coro):
        self.coro = coro

    def done(self):
        return False

    def cancel(self):
        self.coro.close()
        return True


_SCENE_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE Function>\n'
    '<Function Type="Scene" Name="{name}" Path="AI Generated">\n'
    '  <Speed FadeIn="0" FadeOut="0" Duration="0"/>\n'
    '  <FixtureVal ID="1">0,255</FixtureVal>\n'
    '</Function>'
)


@pytest.fixture
def rig(flask_client, monkeypatch):
    client, recorded = flask_client
    import app as app_module
    handles, status_calls, events = [], [], []
    status_ok = {"value": True}

    def submit(coro):
        handles.append(_Handle(coro))
        return handles[-1]

    def send_status(function_id, running):
        status_calls.append((int(function_id), running))
        return (True, "QLC+API|setFunctionStatus|OK") if status_ok["value"] else (False, "TimeoutError: ")

    monkeypatch.setattr(app_module, "_qlc_submit", submit)
    monkeypatch.setattr(app_module, "_start_qlc_loop", lambda: None)
    monkeypatch.setattr(app_module, "_send_function_status", send_status)
    monkeypatch.setattr(app_module, "_emit", lambda event, data: events.append((event, data)))
    monkeypatch.setattr(app_module, "_qlc_started_chases", set())
    monkeypatch.setattr(app_module, "_tap_runners", {})
    monkeypatch.setattr(app_module, "_active_cue_lists", {})
    monkeypatch.setattr(app_module, "_active_audio_chases", {})
    monkeypatch.setattr(app_module, "_fx_running", {})
    monkeypatch.setattr(app_module, "_fx_base", {})
    monkeypatch.setattr(app_module, "_fx_task", None)
    monkeypatch.setattr(app_module, "_audio_react", None)
    monkeypatch.setattr(app_module, "_audio_react_task", None)
    monkeypatch.setattr(app_module, "_stack_rt", {
        "stack_id": None, "index": None, "cue_id": None, "run": 0,
        "fade": None, "following": False, "levels": {}, "overridden": set(), "blackout": False,
    })
    _ok(client.post("/api/scenes/save", json={"name": "Seed", "scene_xml": _SCENE_XML.format(name="Seed")}))
    rig = type("Rig", (), {})()
    rig.client, rig.app, rig.recorded = client, app_module, recorded
    rig.status_calls, rig.events, rig.status_ok = status_calls, events, status_ok
    yield rig
    for h in handles:
        h.coro.close()


def _chase(rig, name, tempo_source="fixed"):
    body = _ok(rig.client.post("/api/chases", json={"name": name, "steps": ["Seed"],
                                                    "tempo_source": tempo_source}))
    return int(body["chase"]["id"])


def _qlc_down(rig, monkeypatch):
    async def refuse(commands):
        raise TimeoutError("no answer")
    monkeypatch.setattr(rig.app, "_qlc_send_commands", refuse)


# ── A failed blackout says so ──

def test_a_blackout_that_never_reached_qlc_is_a_502(rig, monkeypatch):
    _qlc_down(rig, monkeypatch)
    body = _ok(rig.client.post("/api/blackout", json={}), 502)
    assert body["success"] is False
    assert "didn't reach the lights" in body["error"]
    assert rig.app._stack_rt["blackout"] is False


def test_a_failed_blackout_cue_reports_the_error(rig, monkeypatch):
    _qlc_down(rig, monkeypatch)
    result = rig.app.execute_lighting_action({"action": "blackout", "parameters": {}})
    assert result["success"] is False
    assert "didn't reach the lights" in result["error"]
    assert rig.app._stack_rt["blackout"] is False


def test_a_blackout_that_reached_qlc_sets_the_flag(rig):
    body = _ok(rig.client.post("/api/blackout", json={}))
    assert body["success"] is True and body["error"] == ""
    assert rig.app._stack_rt["blackout"] is True


# ── A full blackout stops QLC+'s chases ──

def test_a_full_blackout_stops_chases_running_in_qlc(rig):
    fid = _chase(rig, "Spin")
    _ok(rig.client.post(f"/api/chases/{fid}/start"))
    assert rig.app._qlc_started_chases == {fid}
    _ok(rig.client.post("/api/blackout", json={}))
    assert rig.status_calls[-1] == (fid, False)
    assert rig.app._qlc_started_chases == set()
    assert ("chase_stopped", {"chase_id": fid, "chase_name": "Spin"}) in rig.events
    assert rig.app._stack_rt["blackout"] is True


def test_a_stopped_chase_is_not_stopped_again(rig):
    fid = _chase(rig, "Spin")
    _ok(rig.client.post(f"/api/chases/{fid}/start"))
    _ok(rig.client.post(f"/api/chases/{fid}/stop"))
    rig.status_calls.clear()
    _ok(rig.client.post("/api/blackout", json={}))
    assert rig.status_calls == []


def test_a_group_blackout_leaves_chases_running(rig):
    fid = _chase(rig, "Spin")
    _ok(rig.client.post(f"/api/chases/{fid}/start"))
    _ok(rig.client.post("/api/groups", json={"name": "Front", "fixtures": [1]}))
    rig.status_calls.clear()
    _ok(rig.client.post("/api/blackout", json={"groups": ["Front"]}))
    assert rig.status_calls == []
    assert rig.app._qlc_started_chases == {fid}


def test_a_chase_that_wont_stop_fails_the_blackout(rig):
    fid = _chase(rig, "Spin")
    _ok(rig.client.post(f"/api/chases/{fid}/start"))
    rig.status_ok["value"] = False
    body = _ok(rig.client.post("/api/blackout", json={}), 502)
    assert body["success"] is False and str(fid) in body["error"]
    assert rig.app._stack_rt["blackout"] is False
    assert rig.app._qlc_started_chases == {fid}       # the next blackout tries again
