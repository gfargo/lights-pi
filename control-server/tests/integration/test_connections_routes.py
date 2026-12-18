"""GET /api/connections and POST /api/connections/<id>/pair: built-in MIDI
and OSC, and what an extension adds (docs/EXTENSIONS.md)."""
import json

import extensions as ext
import midi_engine
import osc_backend
import pytest
from flask import Flask


def _cards(client):
    r = client.get("/api/connections")
    assert r.status_code == 200
    body = r.get_json()
    return body, {c["id"]: c for c in body["connections"]}


@pytest.fixture
def fresh_builtins(monkeypatch):
    """MIDI and OSC declared on a registry of this test's own."""
    import app as app_module

    registry = ext.load_all(Flask("scratch"), ext.Core(data_dir=app_module.EXTENSIONS_DATA_DIR), {},
                            entry_points=[])
    midi, osc = app_module._add_builtin_connections(registry.builtin)
    monkeypatch.setattr(app_module, "EXTENSIONS", registry)
    monkeypatch.setattr(app_module, "_midi_connection", midi)
    monkeypatch.setattr(app_module, "_osc_connection", osc)
    monkeypatch.setattr(app_module, "_osc_monitor", osc_backend.OscMonitor())
    return app_module


def test_midi_and_osc_are_always_there(flask_client):
    client, _ = flask_client
    body, cards = _cards(client)
    assert list(cards)[:2] == ["midi", "osc"]
    assert all(c["extension"] is None and not c["can_pair"] for c in cards.values())
    assert [t["id"] for t in body["triggers"]] == ["midi_note", "midi_control", "osc_message"]
    actions = [a["id"] for a in body["actions"]]
    assert actions[:2] == ["scene", "palette"] and "blackout" in actions and "grand_master" in actions
    assert all(a["extension"] is None for a in body["actions"])


def test_midi_messages_show_up(flask_client, fresh_builtins, monkeypatch):
    client, _ = flask_client
    app = fresh_builtins
    monkeypatch.setattr(app, "_midi_mappings_for_dispatch", lambda: [])
    heard = []
    app.EXTENSIONS.core.triggers.listen(heard.append)
    for value in (10, 20, 30):
        app._handle_midi_message("Pad", midi_engine.parse_midi_message([0xB0, 21, value]))
    app._handle_midi_message("Pad", midi_engine.parse_midi_message([0x91, 36, 100]))

    body, cards = _cards(client)
    assert [(m["text"], m["count"], m["note"]) for m in cards["midi"]["received"]] == [
        ("Note 36 ch 2 on, velocity 100", 1, "Pad"), ("CC 21 ch 1 = 30", 3, "Pad")]
    triggers = {t["id"]: t for t in body["triggers"]}
    assert triggers["midi_control"]["count"] == 3
    assert triggers["midi_note"]["last"]["values"] == {
        "number": 36, "channel": 2, "value": 100, "port": "Pad", "pressed": True}
    assert len(heard) == 4


def test_clock_ticks_skip_the_page_and_other_messages_still_reach_it(flask_client, fresh_builtins, monkeypatch):
    """Through the listener's own callback, on a port that is also the MIDI
    clock's: ticks go to the clock alone, notes on to the page."""
    client, _ = flask_client
    app = fresh_builtins
    monkeypatch.setattr(app, "_midi_mappings_for_dispatch", lambda: [])
    monkeypatch.setattr(app, "_call_on_hub_in_order", lambda _lane, fn, *args: fn(*args))

    class Clock:
        def __init__(self):
            self.heard = []

        def message(self, msg, _at):
            self.heard.append(msg[0])

        def reset(self):
            pass

    class Port:
        def ignore_types(self, **_kw):
            pass

    listener, clock = midi_engine.MidiListener(dispatch_fn=app._on_midi_message), Clock()
    listener._ports["Pad"] = Port()
    listener.set_clock_port("Pad", clock)
    callback = listener._make_callback("Pad")
    callback(([0xFA], 0.0))
    for _ in range(24):
        callback(([0xF8], 0.0))
    callback(([0x90, 36, 100], 0.0))
    callback(([0xF8], 0.0))

    body, cards = _cards(client)
    assert [m["text"] for m in cards["midi"]["received"]] == ["Note 36 ch 1 on, velocity 100"]
    assert {t["id"]: t["count"] for t in body["triggers"]}["midi_note"] == 1
    assert clock.heard == [0xFA] + [0xF8] * 25


def test_a_failure_noting_a_midi_message_still_runs_its_mapping(flask_client, fresh_builtins, monkeypatch):
    app = fresh_builtins
    done = []
    monkeypatch.setattr(app, "_midi_mappings_for_dispatch", lambda: [])
    monkeypatch.setattr(app.midi_engine, "dispatch_midi_message", lambda *a: done.append(a) or {"matched": False})
    monkeypatch.setattr(app.connections, "midi_message", lambda msg: 1 / 0)
    app._handle_midi_message("Pad", midi_engine.parse_midi_message([0x90, 36, 100]))
    assert len(done) == 1


def test_midi_status_leaves_out_system_ports(flask_client, fresh_builtins, monkeypatch):
    client, _ = flask_client
    app = fresh_builtins
    monkeypatch.setattr(app._midi_listener, "available", True)
    monkeypatch.setattr(app._midi_listener, "_last_sync_error", None)
    monkeypatch.setattr(app._midi_listener, "_ports", {"Midi Through Port-0": None})
    assert _cards(client)[1]["midi"]["state"] == "waiting"
    monkeypatch.setattr(app._midi_listener, "_ports", {"Midi Through Port-0": None, "nanoKONTROL2": None})
    card = _cards(client)[1]["midi"]
    assert (card["state"], card["detail"]) == ("connected", "nanoKONTROL2")


def test_osc_messages_show_up_both_ways(flask_client, fresh_builtins, monkeypatch):
    client, _ = flask_client
    app = fresh_builtins
    monkeypatch.setattr(app, "_osc_server", object())
    monkeypatch.setattr(app, "_osc_available", lambda: True)
    assert _cards(client)[1]["osc"]["state"] == "waiting"

    app._osc_on_message("10.0.0.2", "/blackout", (1,), {"ok": True, "action": "blackout"})
    app._osc_on_message("10.0.0.2", "/nope", (), {"ok": False, "error": "unknown address: /nope"})

    class Client:
        def send_message(self, address, value):
            pass
    feedback = osc_backend.OscFeedbackClient(lambda h, p: Client(), mode="fixed", host="10.0.0.2", port=9000,
                                             on_sent=app._osc_on_sent)
    feedback.send_message("/scene/3", 1.0)

    body, cards = _cards(client)
    osc = cards["osc"]
    assert osc["state"] == "connected"
    assert [(m["text"], m["ok"]) for m in osc["received"]] == [("/nope", False), ("/blackout 1", True)]
    assert osc["sent"][0]["text"] == "/scene/3 1" and osc["sent"][0]["note"] == "10.0.0.2:9000"
    assert {t["id"]: t["count"] for t in body["triggers"]}["osc_message"] == 2


class _EP:
    name = "box"
    dist = None
    held: dict = {}

    @classmethod
    def load(cls):
        def register(ctx):
            ctx.add_setting("password", label="Password", type="secret")
            cls.held["link"] = ctx.add_connection("link", "Box", settings=["password"],
                                                  status=lambda: ("waiting", "Looking for it"),
                                                  pair=lambda: (True, "Paired"))
            ctx.add_connection("bad", "Bad", status=lambda: 1 / 0)
        return register


def test_an_extensions_connection(flask_client, monkeypatch, tmp_path):
    import app as app_module

    registry = ext.load_all(Flask("scratch"), ext.Core(data_dir=tmp_path, call_all=app_module._call_all_timed), {},
                            entry_points=[_EP()])
    monkeypatch.setattr(app_module, "EXTENSIONS", registry)
    client, _ = flask_client

    saved = client.put("/api/extensions/box/settings", json={"password": "correct-horse"})
    assert saved.get_json() == {"success": True, "values": {"password": None}, "secrets_set": ["password"]}
    read = client.get("/api/extensions/box/settings").get_json()
    assert read["values"] == {"password": None} and read["secrets_set"] == ["password"]
    _EP.held["link"].sent("login correct-horse")

    body, cards = _cards(client)
    assert (cards["box.link"]["state"], cards["box.link"]["settings"]) == ("waiting", ["password"])
    assert cards["box.bad"]["state"] == "error" and "ZeroDivisionError" in cards["box.bad"]["detail"]
    assert cards["box.link"]["sent"][0]["text"].startswith("login ")
    assert "correct-horse" not in json.dumps([body, read, client.get("/api/extensions").get_json()])

    assert client.post("/api/connections/box.link/pair").get_json() == {"success": True, "message": "Paired"}
    assert client.post("/api/connections/box.bad/pair").status_code == 404


def test_a_status_that_hangs_costs_the_page_a_second_once(flask_client, monkeypatch, tmp_path):
    import threading
    import time

    import app as app_module

    release = threading.Event()

    class Slow:
        name, dist = "slow", None

        @staticmethod
        def load():
            return lambda ctx: ctx.add_connection("x", "Slow", status=lambda: release.wait(20) and "connected")

    registry = ext.load_all(Flask("scratch"), ext.Core(data_dir=tmp_path, call_all=app_module._call_all_timed), {},
                            entry_points=[Slow()])
    registry.builtin.add_connection("midi", "MIDI", status=lambda: "connected")
    monkeypatch.setattr(app_module, "EXTENSIONS", registry)
    client, _ = flask_client
    try:
        for longest in (5, 0.5):
            began = time.monotonic()
            cards = _cards(client)[1]
            assert time.monotonic() - began < longest
            assert cards["midi"]["state"] == "connected"
            assert cards["slow.x"]["detail"] == "Didn't answer within 1 s"
    finally:
        release.set()


def test_both_routes_are_device_admin():
    import route_capabilities as rc

    assert rc.capability("list_connections", "GET") == rc.DEVICE_ADMIN
    assert rc.capability("pair_connection", "POST") == rc.DEVICE_ADMIN


def test_page_has_the_tab(flask_client):
    client, _ = flask_client
    html = client.get("/").get_data(as_text=True)
    assert 'id="connections-tab"' in html and "switchTab('connections', this)" in html
    assert 'data-tab="connections"' in html
