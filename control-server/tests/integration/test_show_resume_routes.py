"""Show-day resilience through the app: saving where the show is, putting
the cue stack back after a restart, Resume and Dismiss, blackout surviving a
reboot, the QLC+ watchdog and the brown-out log. The runners are captured,
not run."""
import json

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
    monkeypatch.setattr(app_module, "_fx_running", {})
    monkeypatch.setattr(app_module, "_fx_base", {})
    monkeypatch.setattr(app_module, "_fx_task", None)
    monkeypatch.setattr(app_module, "get_current_channel_values", lambda max_ch=None: {1: 180, 2: 200, 3: 100, 4: 0})
    monkeypatch.setattr(app_module, "_stack_rt", {
        "stack_id": None, "index": None, "cue_id": None, "run": 0,
        "fade": None, "following": False, "levels": {}, "overridden": set(), "blackout": False,
    })
    monkeypatch.setattr(app_module, "_show_resume", {"plan": None, "handled": True, "state": None, "result": None})
    monkeypatch.setattr(app_module, "_show_state_written", None)
    monkeypatch.setattr(app_module, "_qlc_watch", app_module.qlc_watchdog.new_state())
    yield client, app_module
    for h in handles:
        h.coro.close()


def _build_show(client):
    stack = _ok(client.post("/api/cue_stacks", json={"name": "Act 1", "cues": [
        {"number": 1, "look": {"values": {"1": 255}}, "fade_ms": 0},
        {"number": 2, "look": {"values": {"1": 90}}, "fade_ms": 0}]}))["cue_stack"]
    _ok(client.post("/api/effects", json={"name": "Wave", "type": "dimmer_wave", "fixtures": [1]}))
    cl = _ok(client.post("/api/cue_lists", json={"name": "Song", "cues": [
        {"at": "0:00", "action": "blackout"}, {"at": "2:00", "action": "blackout"}]}))
    return stack, (cl.get("cue_list") or cl)["id"]


def _restart(app_module):
    """What a fresh process starts with, then the startup read."""
    app_module._stack_rt.update(stack_id=None, index=None, cue_id=None, blackout=False)
    app_module._fx_running.clear()
    app_module._active_cue_lists.clear()
    return app_module._show_resume_init()


def test_save_restart_and_resume(rig):
    client, app_module = rig
    stack, cl_id = _build_show(client)
    _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={}))
    _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={}))
    _ok(client.post("/api/effects/wave/start"))
    _ok(client.post(f"/api/cue_lists/{cl_id}/go", json={"at": "1:23"}))

    assert app_module._save_show_state_if_changed() is True
    assert app_module._save_show_state_if_changed() is False          # nothing changed
    saved = json.loads(app_module.SHOW_STATE_FILE.read_text())
    assert saved["stack"]["id"] == stack["id"] and saved["effects"] == [1]
    assert saved["cue_lists"][0]["id"] == cl_id and 83000 <= saved["cue_lists"][0]["pos_ms"] < 84000

    plan = _restart(app_module)
    assert plan["stack"]["number"] == 2
    # The cue stack is back on cue 2 by itself, so GO goes to... the end.
    state = _ok(client.get("/api/cue_stacks/active"))
    assert state["current"]["number"] == 2
    assert app_module._fx_running == {} and app_module._active_cue_lists == {}

    status = _ok(client.get("/api/show/resume"))
    assert status["pending"] is True
    assert [e["name"] for e in status["plan"]["effects"]] == ["Wave"]

    # Nothing changed since the restart, so the old file stays for a second restart.
    assert app_module._save_show_state_if_changed() is False
    assert json.loads(app_module.SHOW_STATE_FILE.read_text())["effects"] == [1]

    result = _ok(client.post("/api/show/resume", json={}))
    assert result["success"] is True and result["pending"] is False
    assert result["result"]["effects"] == ["Wave"]
    assert result["result"]["cue_lists"][0]["at"].startswith("1:2")
    assert 1 in app_module._fx_running
    entry = app_module._active_cue_lists[cl_id]
    assert entry["clock"]["paused"] is True and 83000 <= entry["clock"]["pos_ms"] < 84000

    assert client.post("/api/show/resume", json={}).status_code == 409   # only once


def test_dismiss_forgets_it_for_good(rig):
    client, app_module = rig
    stack, cl_id = _build_show(client)
    _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={}))
    _ok(client.post("/api/effects/wave/start"))
    app_module._save_show_state_if_changed()

    _restart(app_module)
    result = _ok(client.post("/api/show/resume", json={"dismiss": True}))
    assert result["result"] == {"dismissed": True}
    assert app_module._fx_running == {}
    assert app_module._save_show_state_if_changed() is True            # the live state replaces the old one
    assert _restart(app_module)["effects"] == []
    assert _ok(client.get("/api/show/resume"))["pending"] is False


def test_stack_only_restart_needs_no_resume(rig):
    client, app_module = rig
    stack, _ = _build_show(client)
    _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={}))
    app_module._save_show_state_if_changed()
    plan = _restart(app_module)
    assert plan["stack"]["number"] == 1
    status = _ok(client.get("/api/show/resume"))
    assert status["pending"] is False and status["plan"]["stack"]["name"] == "Act 1"


def test_old_or_missing_state_offers_nothing(rig):
    client, app_module = rig
    assert _restart(app_module) is None
    app_module.SHOW_STATE_FILE.write_text("garbage")
    assert _restart(app_module) is None
    assert _ok(client.get("/api/show/resume"))["pending"] is False


def test_blackout_survives_a_reboot(rig, monkeypatch):
    client, app_module = rig
    _build_show(client)
    _ok(client.post("/api/blackout", json={}))
    app_module._save_show_state_if_changed()
    assert app_module._show_blacked_out(boot=False) is True

    _restart(app_module)
    assert app_module._show_blacked_out(boot=True) is True
    assert _ok(client.get("/api/cue_stacks/active"))["blackout"] is True

    applied = []
    monkeypatch.setattr(app_module, "set_channel_values", lambda values: applied.append(list(values)) or True)
    monkeypatch.setattr(app_module, "_load_last_look", lambda: {1: 255})
    app_module._boot_restore_last_look()
    app_module._restore_after_qlc_restart()
    assert applied == []                                                # the look stays dark


def test_watchdog_restarts_only_when_the_link_is_down(rig, monkeypatch):
    _client, app_module = rig
    restarts = []
    monkeypatch.setattr(app_module, "_qlc_link_ok", lambda: True)
    for i in range(5):
        app_module._qlc_watchdog_tick(100 + i, probe=lambda: False, service_active=True,
                                      restart=lambda: restarts.append(1) or {"success": True})
    assert app_module._qlc_watch["wedged"] and restarts == []

    monkeypatch.setattr(app_module, "_qlc_link_ok", lambda: False)
    action = app_module._qlc_watchdog_tick(200, probe=lambda: False, service_active=True,
                                           restart=lambda: restarts.append(1) or {"success": True})
    assert action == "restart" and restarts == [1]


def test_power_events_summary(rig, monkeypatch):
    _client, app_module = rig
    log = ("1000.0 lights kernel: hwmon hwmon1: Undervoltage detected!\n"
           "1003.0 lights kernel: hwmon hwmon1: Voltage normalised\n")
    monkeypatch.setattr(app_module, "execute_command", lambda cmd: {"success": True, "output": log, "error": ""})
    s = app_module._power_events_summary(now=1100.0)
    assert s["last_hour"] == 1 and s["longest_s"] == 3.0
    # No matches: journalctl exits 1 with nothing on stderr.
    monkeypatch.setattr(app_module, "execute_command", lambda cmd: {"success": False, "output": "", "error": ""})
    assert app_module._power_events_summary(now=1100.0)["last_day"] == 0
    monkeypatch.setattr(app_module, "execute_command",
                        lambda cmd: {"success": False, "output": "", "error": "No journal files were found."})
    assert app_module._power_events_summary(now=1100.0) is None


def test_watchdog_opens_nothing_while_the_link_is_up(monkeypatch):
    """#187: an HTTP probe every 30 s wedged QLC+. With the link up the check
    must not touch QLC+ at all."""
    import app as app_module
    monkeypatch.setattr(app_module, "_qlc_link_ok", lambda: True)

    def no_connect(*_a, **_k):
        raise AssertionError("must not connect while the link is up")

    monkeypatch.setattr(app_module, "_qlc_run", no_connect)
    assert app_module._qlc_reachable() is True


def test_watchdog_reconnects_only_when_the_link_is_down(monkeypatch):
    import app as app_module
    link = {"up": False}
    calls = []
    monkeypatch.setattr(app_module, "_qlc_link_ok", lambda: link["up"])

    def run(coro, timeout=10):
        calls.append(coro.cr_code.co_name)
        coro.close()
        link["up"] = True              # the reconnect worked

    monkeypatch.setattr(app_module, "_qlc_run", run)
    assert app_module._qlc_reachable() is True
    assert calls == ["_ensure_qlc_ws"]

    link["up"] = False

    def fail(coro, timeout=10):
        coro.close()
        raise TimeoutError("timed out during opening handshake")

    monkeypatch.setattr(app_module, "_qlc_run", fail)
    assert app_module._qlc_reachable() is False
