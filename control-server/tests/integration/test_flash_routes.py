"""Momentary flash and effect speed through the routes. The test workspace
has a dimmer on channel 1 (fixture 1) and an RGB fixture on channels 2-4
(fixture 2). Writes go through the real _qlc_send_commands, so the flash
layer filters them as it does on the Pi; only the socket send is faked."""
import json

import app as _app_module
import flash_layer
import pytest

_REAL_SEND = _app_module._qlc_send_commands


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


@pytest.fixture
def rig(flask_client, monkeypatch):
    client, _recorded = flask_client
    import app as app_module
    sent: list[str] = []
    output = {1: 40, 2: 200, 3: 100, 4: 0}

    async def send_raw(commands):
        sent.extend(commands)

    async def fetch(max_ch):
        return {ch: v for ch, v in output.items() if ch <= max_ch}

    monkeypatch.setattr(app_module, "_qlc_send_commands", _REAL_SEND)
    monkeypatch.setattr(app_module, "_qlc_send_raw", send_raw)
    monkeypatch.setattr(app_module, "_fetch_channel_values", fetch)
    monkeypatch.setattr(app_module, "_flash", flash_layer.FlashLayer())
    monkeypatch.setattr(app_module, "_flash_sio_owners", set())
    monkeypatch.setattr(app_module, "_fx_speed", {"multiplier": 1.0, "gen": 0})
    groups = {"Front": {"fixtures": ["1"]}, "Wash": {"fixtures": ["2"]}}
    app_module.GROUPS_FILE.write_text(json.dumps(groups))
    return client, sent, app_module


def _levels(sent):
    out = {}
    for cmd in sent:
        parsed = flash_layer.parse_channel_command(cmd)
        if parsed:
            out[parsed[0]] = parsed[1]
    return out


def test_press_holds_the_group_and_release_restores(rig):
    client, sent, _app = rig
    d = _ok(client.post("/api/flash", json={"group": "Front"}))
    assert d["success"] and d["channels"] == 1
    assert _levels(sent) == {1: 255}
    assert [h["id"] for h in _ok(client.get("/api/flash"))["holds"]] == [d["hold"]]

    sent.clear()
    r = _ok(client.post(f"/api/flash/{d['hold']}/release"))
    assert r["holds"] == [] and _levels(sent) == {1: 40}   # the level fetched at press


def test_writes_under_a_flash_are_held_and_land_on_release(rig):
    client, sent, app = rig
    hold = _ok(client.post("/api/flash", json={"group": "Front"}))["hold"]
    sent.clear()
    app.set_channel_values([(1, 90), (2, 10)])
    assert _levels(sent) == {1: 255, 2: 10}        # channel 1 stays flashed
    sent.clear()
    _ok(client.post(f"/api/flash/{hold}/release"))
    assert _levels(sent) == {1: 90}                # back to the newest look


def test_level_and_rgb_fixtures(rig):
    client, sent, _app = rig
    _ok(client.post("/api/flash", json={"group": "Wash", "level": "50%"}))
    assert _levels(sent) == {2: 200, 3: 128, 4: 128}  # HTP: 200 stays 200


def test_solo_holds_everything_else_dark(rig):
    client, sent, _app = rig
    hold = _ok(client.post("/api/flash", json={"group": "Front", "solo": True}))["hold"]
    assert _levels(sent) == {1: 255, 2: 0, 3: 0, 4: 0}
    sent.clear()
    _ok(client.post(f"/api/flash/{hold}/release"))
    assert _levels(sent) == {1: 40, 2: 200, 3: 100, 4: 0}


def test_same_key_replaces_and_release_by_key(rig):
    client, sent, _app = rig
    _ok(client.post("/api/flash", json={"group": "Front", "key": "pad-1"}))
    _ok(client.post("/api/flash", json={"group": "Wash", "key": "pad-1"}))
    holds = _ok(client.get("/api/flash"))["holds"]
    assert len(holds) == 1 and holds[0]["key"] == "pad-1"
    sent.clear()
    r = _ok(client.post("/api/flash/release", json={"key": "pad-1"}))
    assert r["holds"] == [] and _levels(sent) == {2: 200, 3: 100, 4: 0}


def test_release_everything(rig):
    client, _sent, _app = rig
    _ok(client.post("/api/flash", json={"group": "Front"}))
    _ok(client.post("/api/flash", json={"fixtures": [2]}))
    assert _ok(client.post("/api/flash/release"))["holds"] == []


@pytest.mark.parametrize("body,error", [
    ({}, "Name a group"),
    ({"group": "Nope"}, "No fixtures"),
    ({"fixtures": "1"}, "must be a list"),
    ({"palette": "Nope"}, "No palette"),
])
def test_bad_requests(rig, body, error):
    client, sent, _app = rig
    d = _ok(client.post("/api/flash", json=body), 400)
    assert error in d["error"] and sent == []


def test_unknown_hold_releases_nothing(rig):
    client, sent, _app = rig
    assert _ok(client.post("/api/flash/99/release"))["released_channels"] == 0
    assert sent == []


def test_blackout_drops_flashes(rig):
    client, sent, _app = rig
    _ok(client.post("/api/flash", json={"group": "Front"}))
    sent.clear()
    _ok(client.post("/api/blackout", json={}))
    assert _ok(client.get("/api/flash"))["holds"] == []
    assert _levels(sent).get(1) == 0               # the blackout wins, nothing restored over it


def test_socket_disconnect_releases_its_flashes(rig):
    _client, sent, app = rig
    sio = app.socketio.test_client(app.app)
    ack = sio.emit("flash_press", {"group": "Front", "key": "pad"}, callback=True)
    assert ack["success"]
    other = _ok(_client.post("/api/flash", json={"group": "Wash"}))["hold"]
    # Another connection can't release this one's flash by id.
    sio2 = app.socketio.test_client(app.app)
    assert not sio2.emit("flash_release", {"hold": ack["hold"]}, callback=True)["success"]
    assert not sio2.emit("flash_release", {"hold": other}, callback=True)["success"]
    sio2.disconnect()
    sent.clear()
    sio.disconnect()
    holds = _ok(_client.get("/api/flash"))["holds"]
    assert [h["id"] for h in holds] == [other]
    assert _levels(sent) == {1: 40}


def test_flash_state_events_count_owners(rig):
    client, _sent, app = rig
    q = app.EVENT_BUS.subscribe(["flash_state"])
    try:
        _ok(client.post("/api/flash", json={"group": "Front"}))
        sio = app.socketio.test_client(app.app)
        assert sio.emit("flash_press", {"group": "Wash", "key": "pad"}, callback=True)["success"]
        assert sio.emit("flash_press", {"group": "Front", "key": "pad2"}, callback=True)["success"]
        sio.disconnect()
        _ok(client.post("/api/blackout", json={}))
        states = []
        while not q.empty():
            states.append(q.get_nowait()["data"])
    finally:
        app.EVENT_BUS.unsubscribe(q)
    # API, then one connection holding two flashes, then it drops, then the blackout.
    assert [(len(s["holds"]), s["owners"]) for s in states] == [(1, 1), (2, 2), (3, 2), (1, 1), (0, 0)]


def test_effect_speed(rig):
    client, _sent, _app = rig
    assert _ok(client.get("/api/effects/speed"))["multiplier"] == 1
    d = _ok(client.post("/api/effects/speed", json={"multiplier": 2}))
    assert d["multiplier"] == 2 and d["speed_multiplier"] == 2
    assert _ok(client.get("/api/effects"))["speed_multiplier"] == 2
    assert _ok(client.post("/api/effects/speed", json={"multiplier": "½"}))["multiplier"] == 0.5
    assert "must be one of" in _ok(client.post("/api/effects/speed", json={"multiplier": 3}), 400)["error"]
    assert _ok(client.get("/api/effects/speed"))["multiplier"] == 0.5


def test_osc_flash_resolves_the_group_slug(rig):
    client, sent, app = rig
    osc = app._OscActions()
    osc.flash_press("front")                       # /flash/front → group "Front"
    osc.flash_press("front")                       # a second press replaces, never stacks
    holds = _ok(client.get("/api/flash"))["holds"]
    assert [(h["owner"], h["key"]) for h in holds] == [("osc", "group:Front")]
    sent.clear()
    osc.flash_release("front")
    assert _ok(client.get("/api/flash"))["holds"] == [] and _levels(sent) == {1: 40}
    osc.effects_speed("2")
    assert _ok(client.get("/api/effects/speed"))["multiplier"] == 2


def test_midi_flash_pad(rig):
    client, sent, app = rig
    actions = app._midi_actions()
    actions["flash_press"]("pad1", {"type": "flash", "group": "Wash", "level": 255, "solo": True})
    assert _levels(sent) == {1: 0, 2: 255, 3: 255, 4: 255}
    sent.clear()
    actions["flash_release"]("pad1")
    assert _levels(sent) == {1: 40, 2: 200, 3: 100, 4: 0}
    assert _ok(client.get("/api/flash"))["holds"] == []



def test_timed_flash_releases_itself(rig, monkeypatch):
    client, sent, app = rig
    timers = []
    monkeypatch.setattr(app, "_flash_later", lambda s, fn: timers.append((s, fn)))
    d = _ok(client.post("/api/flash", json={"group": "Front", "key": "k", "seconds": 0.5}))
    assert d["release_in"] == 0.5 and [s for s, _ in timers] == [0.5]
    # Pressed again under the same key before the first timer fires: that
    # timer finds its hold gone and lets go of nothing.
    again = _ok(client.post("/api/flash", json={"group": "Front", "key": "k", "seconds": 2}))
    sent.clear()
    timers[0][1]()
    assert [h["id"] for h in _ok(client.get("/api/flash"))["holds"]] == [again["hold"]]
    assert sent == []
    timers[1][1]()
    assert _ok(client.get("/api/flash"))["holds"] == [] and _levels(sent) == {1: 40}


@pytest.mark.parametrize("seconds,error", [(True, "number"), ("x", "number"), (-1, "between"),
                                           (61, "between"), (float("inf"), "between")])
def test_bad_seconds(rig, seconds, error):
    client, sent, _app = rig
    body = json.dumps({"group": "Front", "seconds": seconds})   # allows Infinity
    r = client.post("/api/flash", data=body, content_type="application/json")
    assert error in _ok(r, 400)["error"] and sent == []


def test_flash_later_runs_after_the_delay():
    import threading
    done = threading.Event()
    _app_module._flash_later(0.01, done.set)
    assert done.wait(2)
