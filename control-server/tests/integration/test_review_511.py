"""Review probes for PR #511. Each should fail on the PR."""
import json

import extensions as ext
import midi_engine
import pytest
import route_capabilities as rc
import trigger_bindings
from flask import Flask


@pytest.fixture
def editor(flask_client, monkeypatch):
    import app as app_module
    client, _ = flask_client
    monkeypatch.setattr(app_module, "_bindings_runner",
                        trigger_bindings.Runner(lambda fn: fn(), app_module._run_bound_action))
    monkeypatch.setattr(app_module, "_bindings_learn", trigger_bindings.Learn())
    monkeypatch.setattr(app_module, "_bindings_cache", None)
    monkeypatch.setattr(app_module, "_midi_mappings_for_dispatch", lambda: [])
    blackouts = []
    monkeypatch.setattr(app_module, "_do_blackout", lambda groups=None, **kw: blackouts.append(1) or {"success": True})
    return client, app_module, blackouts


def note(app_module, number=36, channel=0, velocity=100):
    app_module._handle_midi_message("Pad", midi_engine.parse_midi_message([0x90 | channel, number, velocity]))


PAD = {"id": "midi_note", "match": {"number": 36, "channel": 1, "pressed": True}}


# 1. A stored binding is not re-checked: one bad one stops the rest.
def test_load_rejects_a_scale_that_divides_by_zero():
    bad = {"id": "b000001", "trigger": PAD,
           "action": {"id": "grand_master", "values": {"percent": {"from": "value", "scale": [5, 5, 0, 100]}}}}
    loaded = trigger_bindings.load({"bindings": [bad]})
    if loaded:
        trigger_bindings.action_values(loaded[0], {"value": 5})   # ZeroDivisionError on the PR


def test_one_malformed_restored_binding_does_not_stop_the_others(editor):
    client, app_module, blackouts = editor
    bad = {"id": "b000001", "name": "bad", "trigger": PAD,
           "action": {"id": "grand_master", "values": {"percent": {"from": "value", "scale": [5, 5, 0, 100]}}}}
    good = {"id": "b000002", "name": "good", "trigger": PAD, "action": {"id": "blackout", "values": {}}}
    app_module.TRIGGERS_FILE.write_text(json.dumps({"bindings": [bad, good]}))
    note(app_module)
    assert blackouts == [1]


# 2. Test is tagged show.run but runs look.recall routes and any extension action.
def test_test_route_needs_what_its_action_needs():
    need = rc.required("test_binding", "POST", {"action": {"id": "scene", "values": {"scene": "x"}}})
    assert rc.LOOK_RECALL in need
    need = rc.required("test_binding", "POST", {"action": {"id": "obs.mute", "values": {}}})
    assert rc.DEVICE_ADMIN in need


# 3. An extension action's message is shown unredacted (pairing strikes secrets).
class _EP:
    name = "box"
    dist = None

    @classmethod
    def load(cls):
        def register(ctx):
            ctx.add_setting("password", label="Password", type="secret")
            ctx.add_action("login", "Log in",
                           run=lambda v: (False, f"login {ctx.settings()['password']} refused"))
        return register


def test_action_messages_do_not_leak_extension_secrets(editor, monkeypatch, tmp_path):
    client, app_module, _ = editor
    registry = ext.load_all(Flask("scratch"), ext.Core(data_dir=tmp_path, call_all=app_module._call_all_timed), {},
                            entry_points=[_EP()])
    app_module._add_builtin_connections(registry.builtin)
    monkeypatch.setattr(app_module, "EXTENSIONS", registry)
    assert client.put("/api/extensions/box/settings", json={"password": "correct-horse"}).get_json()["success"]
    r = client.post("/api/bindings", json={"trigger": PAD, "action": {"id": "box.login", "values": {}}})
    b = r.get_json()["binding"]
    t = client.post("/api/bindings/test", json=b).get_json()
    listed = client.get("/api/bindings").get_json()
    assert "correct-horse" not in json.dumps([t, listed])


# 4. A deleted (or disabled) binding still runs firings already queued.
def test_deleted_binding_does_not_run_queued_firings(editor, monkeypatch):
    client, app_module, blackouts = editor
    started = []
    monkeypatch.setattr(app_module, "_bindings_runner",
                        trigger_bindings.Runner(started.append, app_module._run_bound_action))
    b = client.post("/api/bindings", json={"trigger": PAD, "action": {"id": "blackout", "values": {}}}).get_json()["binding"]
    for _ in range(4):
        note(app_module)              # first one "in flight", three waiting
    client.delete(f"/api/bindings/{b['id']}")
    for fn in started:
        fn()
    assert len(blackouts) <= 1
