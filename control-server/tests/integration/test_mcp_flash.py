"""The MCP flash and effect speed tools through the real Flask routes. The
test workspace has a dimmer on channel 1 (fixture 1) and an RGB fixture on
channels 2-4 (fixture 2). Timed releases are captured, not slept on."""
import json

import flash_layer
import pytest


@pytest.fixture
def mcp(mcp_flask_client, monkeypatch):
    mcp_module, _, _ = mcp_flask_client
    import app as app_module
    sent: list[str] = []
    timers: list[tuple[float, object]] = []

    async def send_raw(commands):
        sent.extend(commands)

    async def fetch(max_ch):
        return {ch: v for ch, v in {1: 40, 2: 200, 3: 100, 4: 0}.items() if ch <= max_ch}

    monkeypatch.setattr(app_module, "_qlc_send_raw", send_raw)
    monkeypatch.setattr(app_module, "_fetch_channel_values", fetch)
    monkeypatch.setattr(app_module, "_flash", flash_layer.FlashLayer())
    monkeypatch.setattr(app_module, "_flash_later", lambda s, fn: timers.append((s, fn)))
    monkeypatch.setattr(app_module, "_fx_speed", {"multiplier": 1.0, "gen": 0})
    app_module.GROUPS_FILE.write_text(json.dumps({"Front": {"fixtures": ["1"]},
                                                  "Wash": {"fixtures": ["2"]}}))
    return mcp_module, sent, timers


def _levels(sent):
    out = {}
    for cmd in sent:
        parsed = flash_layer.parse_channel_command(cmd)
        if parsed:
            out[parsed[0]] = parsed[1]
    return out


def test_flash_is_timed_by_default(mcp):
    m, sent, timers = mcp
    r = m.flash(groups=["Front"])
    assert r["success"] and r["release_in"] == 1 and _levels(sent) == {1: 255}
    assert [h["id"] for h in m.list_flashes()["holds"]] == [r["hold"]]
    (seconds, fire), = timers
    assert seconds == 1
    sent.clear()
    fire()                                          # the timer lets go
    assert m.list_flashes()["holds"] == [] and _levels(sent) == {1: 40}


def test_held_flash_and_release_by_hold_key_or_all(mcp):
    m, sent, timers = mcp
    a = m.flash(groups=["Front"], seconds=0)
    assert a["success"] and "release_in" not in a and timers == []
    m.flash(fixtures=[2], level="50%", seconds=None, key="wash")
    assert len(m.list_flashes()["holds"]) == 2
    sent.clear()
    assert m.release_flash(key="wash")["success"]
    assert _levels(sent) == {2: 200, 3: 100, 4: 0}
    assert m.release_flash(hold=a["hold"])["holds"] == []
    m.flash(groups=["Front"], seconds=None)
    assert m.release_flash()["holds"] == []


def test_solo_and_palette(mcp):
    m, sent, _timers = mcp
    m.flash(groups=["Wash"], solo=True, seconds=0)
    assert _levels(sent) == {1: 0, 2: 255, 3: 255, 4: 255}
    assert m.flash(palette="Nope")["success"] is False


@pytest.mark.parametrize("seconds", [-1, 61, "soon"])
def test_bad_seconds_flash_nothing(mcp, seconds):
    m, sent, timers = mcp
    r = m.flash(groups=["Front"], seconds=seconds)
    assert r["success"] is False and r["status_code"] == 400 and "seconds" in r["error"]
    assert sent == [] and timers == []


def test_flash_needs_a_target(mcp):
    m, _sent, _timers = mcp
    assert "Name a group" in m.flash()["error"]


def test_set_effect_speed(mcp):
    m, _sent, _timers = mcp
    assert m.set_effect_speed(2)["multiplier"] == 2
    assert m.set_effect_speed("½")["multiplier"] == 0.5
    assert m.set_effect_speed(3)["success"] is False
