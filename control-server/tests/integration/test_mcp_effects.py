"""The MCP effect tools through the real Flask routes: create, describe,
update (speed merged, not replaced), reshuffle, tap tempo, and the cue
stack / cue list effect triggers the tool docs describe. Fixture 2 is the
test workspace's RGB fixture (channels 2-4)."""
import pytest


@pytest.fixture
def mcp(mcp_flask_client, monkeypatch):
    mcp_module, _, _ = mcp_flask_client
    import app as app_module

    class _H:
        def __init__(self, coro):
            coro.close()                      # the runner isn't needed here

        def done(self):
            return False

        def cancel(self):
            return True

    monkeypatch.setattr(app_module, "_qlc_submit", lambda coro: _H(coro))
    monkeypatch.setattr(app_module, "get_current_channel_values", lambda max_ch=None: {})
    monkeypatch.setattr(app_module, "_fx_running", {})
    monkeypatch.setattr(app_module, "_fx_base", {})
    monkeypatch.setattr(app_module, "_fx_task", None)
    monkeypatch.setattr(app_module, "_fx_taps", [])
    monkeypatch.setattr(app_module, "_fx_tap_bpm", None)
    return mcp_module, app_module


def test_effect_crud_and_reshuffle(mcp):
    m, app_module = mcp
    made = m.create_effect("Sea drift", type="color_cycle", fixtures=[2],
                           colors=["#0030ff", "#00a0a0", "#00ff40"], seconds_per_color=90,
                           each_fixture="random", seed=1234)
    assert made["success"], made
    e = made["effect"]
    assert e["fixtures"] == [2] and e["mode"] == "random" and e["seed"] == 1234
    assert e["speed"]["mode"] == "time" and e["speed"]["seconds"] == 90

    got = m.describe_effect("sea drift")
    assert got["effect"]["id"] == e["id"] and got["effect"]["running"] is False
    assert m.describe_effect("nope")["status_code"] == 404

    # Only what's passed changes; a speed tweak keeps the rest of the speed.
    up = m.update_effect("Sea drift", hold=0.4, bpm=100)["effect"]
    assert up["hold"] == 0.4 and up["seed"] == 1234 and up["colors"] == e["colors"]
    assert up["speed"] == {"mode": "time", "bpm": 100.0, "seconds": 90.0}
    beats = m.update_effect("Sea drift", speed_mode="bpm", beats=8)["effect"]
    assert beats["speed"]["mode"] == "bpm" and beats["beats"] == 8
    back = m.update_effect("Sea drift", seconds_per_color=30, each_fixture="chase", spread=1)["effect"]
    assert back["speed"]["mode"] == "time" and back["speed"]["seconds"] == 30 and back["mode"] == "chase"
    assert m.update_effect("Sea drift")["success"] is False            # nothing to change
    assert m.update_effect("nope", bpm=90)["status_code"] == 404

    m.update_effect("Sea drift", each_fixture="random")
    assert m.start_effect("Sea drift")["success"]
    new = m.reshuffle_effect("Sea drift")["effect"]
    assert new["seed"] != 1234 and new["running"]
    assert m.update_effect("Sea drift", seed=1234)["effect"]["seed"] == 1234   # bring a shuffle back

    taps = [m.tap_tempo() for _ in range(3)]
    assert taps[-1]["taps"] == 3 and taps[-1]["tap_bpm"]
    assert m.delete_effect("Sea drift")["success"]


def test_cue_triggers_from_the_tool_docs(mcp):
    m, app_module = mcp
    m.create_effect("Sea drift", type="color_cycle", fixtures=[2], colors=["#00f", "#0aa", "#0f4"])
    m.create_palette("Warm wash", kind="color", values={"2": 255, "3": 140, "4": 40})
    stack = m.create_cue_stack("Show", cues=[
        {"number": 1, "palette": "Warm wash", "effects_start": ["Sea drift"]},
        {"number": 2, "look": {"values": {"1": 0}}, "effects_stop": "all"}])
    assert stack["success"], stack
    m.cue_stack_go("Show")
    assert len(app_module._fx_running) == 1
    m.cue_stack_go("Show")
    assert app_module._fx_running == {}
    assert app_module.execute_lighting_action(
        {"action": "start_effect", "parameters": {"effect": "Sea drift"}})["success"]
    assert app_module.execute_lighting_action(
        {"action": "apply_palette", "parameters": {"palette": "Warm wash"}})["success"]
