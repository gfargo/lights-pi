"""A blackout that reaches the lights, or says it didn't.

- A blackout whose write never reached QLC+ answers 502 and leaves the
  BLACKOUT flag alone.
- A full blackout stops the chases the server started inside QLC+; a group
  blackout doesn't.
- Cue lists, batch, the AI and MIDI start and stop chases through the same
  helpers as the Chases tab (tap tempo, blackout flag, chase_started).
- Deleting a running chase stops it first.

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
    monkeypatch.setattr(app_module, "_send_function_stops",
                        lambda ids: {fid: send_status(fid, False)[0] for fid in ids})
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



def test_a_chase_gone_from_the_workspace_never_fails_a_blackout(rig):
    """After a workspace switch or restore the old ids mean nothing in QLC+:
    a stop that gets no answer must not fail this and every later blackout."""
    rig.app._qlc_started_chases.add(98765)      # not a chase in this workspace
    rig.status_ok["value"] = False             # QLC+ wouldn't answer a stop for it
    body = _ok(rig.client.post("/api/blackout", json={}))
    assert body["success"] is True
    assert (98765, False) not in rig.status_calls
    assert rig.app._qlc_started_chases == set()
    assert not any(e == "chase_stopped" for e, _ in rig.events)


def test_a_qlc_restart_forgets_the_started_chases(rig, monkeypatch):
    """A restarted QLC+ runs nothing until told to, so the list starts again."""
    class Host:
        def __init__(self, can):
            self._can = can
        def can(self, what):
            return self._can
        def restart_qlc(self):
            return {"success": True}
    monkeypatch.setattr(rig.app, "_ensure_even_master", lambda: None)
    rig.app._qlc_started_chases.update({1, 2})
    monkeypatch.setattr(rig.app, "HOST", Host(can=False))
    rig.app._restart_qlc()
    assert rig.app._qlc_started_chases == {1, 2}   # not restarted here: nothing forgotten
    monkeypatch.setattr(rig.app, "HOST", Host(can=True))
    rig.app._restart_qlc()
    assert rig.app._qlc_started_chases == set()


# ── Cue lists, batch, AI and MIDI go through the chase helpers ──

def test_a_start_chase_cue_ends_the_blackout_and_says_so(rig):
    fid = _chase(rig, "Spin")
    rig.app._stack_rt["blackout"] = True
    result = rig.app.execute_lighting_action({"action": "start_chase", "parameters": {"chase": "Spin"}})
    assert result == {"success": True, "output": "Started chase 'Spin'", "error": ""}
    assert rig.app._stack_rt["blackout"] is False
    assert ("chase_started", {"chase_id": fid, "chase_name": "Spin"}) in rig.events


def test_a_start_chase_cue_runs_a_tap_chase_on_the_tap_clock(rig):
    fid = _chase(rig, "Tapped", tempo_source="tap")
    result = rig.app.execute_lighting_action({"action": "start_chase", "parameters": {"chase": fid}})
    assert result["success"] is True
    assert str(fid) in rig.app._tap_runners
    assert rig.status_calls == []                     # not handed to QLC+'s own timing


def test_a_stop_chase_cue_stops_a_tap_chase(rig):
    fid = _chase(rig, "Tapped", tempo_source="tap")
    _ok(rig.client.post(f"/api/chases/{fid}/start"))
    assert str(fid) in rig.app._tap_runners
    result = rig.app.execute_lighting_action({"action": "stop_chase", "parameters": {"chase": "Tapped"}})
    assert result["success"] is True and result["output"] == "Stopped chase 'Tapped'"
    assert str(fid) not in rig.app._tap_runners


def test_batch_start_chase_is_tracked_for_the_blackout(rig):
    fid = _chase(rig, "Spin")
    _ok(rig.client.post("/api/batch", json={"actions": [{"action": "start_chase", "parameters": {"chase": "Spin"}}]}))
    assert rig.app._qlc_started_chases == {fid}


def test_an_unknown_chase_cue_still_says_not_found(rig):
    result = rig.app.execute_lighting_action({"action": "stop_chase", "parameters": {"chase": "Nope"}})
    assert result == {"success": False, "output": "", "error": "Chase not found: Nope"}


def test_midi_chase_toggle_uses_the_chase_helpers(rig):
    fid = _chase(rig, "Tapped", tempo_source="tap")
    rig.app._stack_rt["blackout"] = True
    assert rig.app._midi_start_chase(str(fid)) is True
    assert str(fid) in rig.app._tap_runners
    assert ("chase_started", {"chase_id": fid, "chase_name": "Tapped"}) in rig.events
    assert rig.app._midi_stop_chase(str(fid)) is True
    assert str(fid) not in rig.app._tap_runners
    assert ("chase_stopped", {"chase_id": fid, "chase_name": "Tapped"}) in rig.events


def test_a_full_blackout_says_it_stopped_a_tap_chase(rig):
    fid = _chase(rig, "Tapped", tempo_source="tap")
    _ok(rig.client.post(f"/api/chases/{fid}/start"))
    _ok(rig.client.post("/api/blackout", json={}))
    assert rig.app._tap_runners == {}
    assert rig.events.count(("chase_stopped", {"chase_id": fid, "chase_name": "Tapped"})) == 1


# ── Deleting a running chase stops it first ──

def test_deleting_a_running_qlc_chase_stops_it(rig):
    fid = _chase(rig, "Spin")
    _ok(rig.client.post(f"/api/chases/{fid}/start"))
    _ok(rig.client.delete(f"/api/chases/{fid}"))
    assert rig.status_calls[-1] == (fid, False)
    assert rig.app._qlc_started_chases == set()
    assert rig.app._find_function_element(str(fid), function_type="Chaser") is None


def test_deleting_a_running_tap_chase_stops_its_runner(rig):
    fid = _chase(rig, "Tapped", tempo_source="tap")
    _ok(rig.client.post(f"/api/chases/{fid}/start"))
    _ok(rig.client.delete("/api/chases/Tapped"))
    assert str(fid) not in rig.app._tap_runners


def test_a_running_chase_that_wont_stop_is_not_deleted(rig):
    fid = _chase(rig, "Spin")
    _ok(rig.client.post(f"/api/chases/{fid}/start"))
    rig.status_ok["value"] = False
    body = _ok(rig.client.delete(f"/api/chases/{fid}"), 502)
    assert "didn't stop" in body["error"]
    assert rig.app._find_function_element(str(fid), function_type="Chaser") is not None


def test_deleting_an_idle_chase_sends_nothing_to_qlc(rig):
    fid = _chase(rig, "Spin")
    _ok(rig.client.delete(f"/api/chases/{fid}"))
    assert rig.status_calls == []
