"""The trigger editor's routes: bindings stored, run when their trigger
fires (as a local command), Learn, Test, and in show snapshots. The MIDI
tab's own mappings keep running beside them."""
import json

import flash_limits
import midi_engine
import pytest
import show_snapshot
import trigger_bindings


@pytest.fixture
def editor(flask_client, monkeypatch):
    """Bindings run at once, on the caller, and blackouts are counted."""
    import app as app_module
    client, _ = flask_client
    monkeypatch.setattr(app_module, "_bindings_runner",
                        trigger_bindings.Runner(lambda fn: fn(), app_module._run_bound_action))
    monkeypatch.setattr(app_module, "_bindings_learn", trigger_bindings.Learn())
    monkeypatch.setattr(app_module, "_bindings_cache", None)
    monkeypatch.setattr(app_module, "_midi_mappings_for_dispatch", lambda: [])
    blackouts = []

    def blackout(groups=None, **_kw):
        blackouts.append(app_module._request_origin())
        return {"success": True}
    monkeypatch.setattr(app_module, "_do_blackout", blackout)
    return client, app_module, blackouts


def add(client, **over):
    raw = {"name": "Pad 1 blacks out",
           "trigger": {"id": "midi_note", "match": {"number": 36, "channel": 1, "pressed": True}},
           "action": {"id": "blackout", "values": {}}}
    raw.update(over)
    r = client.post("/api/bindings", json=raw)
    assert r.status_code == 201, r.get_json()
    return r.get_json()["binding"]


def note(app_module, number=36, channel=0, velocity=100):
    app_module._handle_midi_message("Pad", midi_engine.parse_midi_message([0x90 | channel, number, velocity]))


def test_stored_listed_changed_and_deleted(editor):
    client, app_module, _ = editor
    b = add(client)
    assert json.loads(app_module.TRIGGERS_FILE.read_text())["bindings"][0]["id"] == b["id"]
    listed = client.get("/api/bindings").get_json()
    assert [x["id"] for x in listed["bindings"]] == [b["id"]]
    assert listed["bindings"][0]["missing"] == [] and listed["bindings"][0]["last"] is None

    r = client.put(f"/api/bindings/{b['id']}", json={**b, "enabled": False})
    assert r.status_code == 200 and r.get_json()["binding"]["enabled"] is False
    assert client.put("/api/bindings/b99999999", json=b).status_code == 404
    assert client.delete(f"/api/bindings/{b['id']}").status_code == 200
    assert client.get("/api/bindings").get_json()["bindings"] == []
    assert client.delete(f"/api/bindings/{b['id']}").status_code == 404


def test_refused_with_a_reason(editor):
    client, _, _ = editor
    r = client.post("/api/bindings", json={"trigger": {"id": "midi_note"}, "action": {"id": "nope"}})
    assert r.status_code == 400 and "No action named nope" in r.get_json()["error"]


def test_a_midi_note_runs_its_binding_as_a_local_command(editor):
    client, app_module, blackouts = editor
    b = add(client)
    note(app_module)                        # pressed: runs
    note(app_module, velocity=0)            # released: doesn't
    note(app_module, number=37)             # another pad: doesn't
    note(app_module, channel=1)             # another channel: doesn't
    assert blackouts == [flash_limits.LOCAL]
    last = client.get("/api/bindings").get_json()["bindings"][0]["last"]
    assert last["ok"] and last["count"] == 1

    client.put(f"/api/bindings/{b['id']}", json={**b, "enabled": False})
    note(app_module)
    assert len(blackouts) == 1


def test_the_midi_tabs_own_mapping_still_runs_beside_it(editor, monkeypatch):
    client, app_module, blackouts = editor
    mappings = [{"id": "m1", "input": {"type": "note", "number": 36, "channel": 0}, "action": {"type": "blackout"}}]
    monkeypatch.setattr(app_module, "_midi_mappings_for_dispatch", lambda: mappings)
    add(client)
    note(app_module)
    assert len(blackouts) == 2              # the mapping, then the binding
    listed = client.get("/api/bindings").get_json()
    assert listed["midi_mappings"] == 1 and listed["bindings"][0]["midi_tab_too"] is True


def test_an_osc_fader_sets_the_grand_master_through_the_scale(editor, monkeypatch):
    client, app_module, _ = editor
    calls = []
    monkeypatch.setattr(app_module, "_binding_core_call", lambda *a: calls.append(a) or (True, ""))
    add(client, trigger={"id": "osc_message", "match": {"address": "/master"}},
        action={"id": "grand_master", "values": {"percent": {"from": "value", "scale": [0, 1, 0, 100]}}})
    app_module.EXTENSIONS.builtin.fire_trigger("osc_message", address="/master", value=0.25)
    app_module.EXTENSIONS.builtin.fire_trigger("osc_message", address="/other", value=1.0)
    assert calls == [("POST", "/api/grand_master", {"percent": 25})]


def test_a_number_from_the_trigger_can_name_a_scene(editor, monkeypatch):
    client, app_module, _ = editor
    calls = []
    monkeypatch.setattr(app_module, "_binding_core_call", lambda *a: calls.append(a) or (True, ""))
    add(client, trigger={"id": "osc_message", "match": {"address": "/scene"}},
        action={"id": "scene", "values": {"scene": {"from": "value"}}})
    app_module.EXTENSIONS.builtin.fire_trigger("osc_message", address="/scene", value=3)
    assert calls == [("POST", "/api/scenes/3/activate", {})]


def test_a_failed_action_is_shown_on_the_binding(editor):
    client, app_module, _ = editor
    add(client, action={"id": "scene", "values": {"scene": "No such scene"}})
    note(app_module)
    last = client.get("/api/bindings").get_json()["bindings"][0]["last"]
    assert last["ok"] is False and last["message"]


def test_learn_fills_in_the_next_trigger(editor):
    client, app_module, _ = editor
    assert client.get("/api/bindings/learn").get_json()["learning"] is False
    assert client.post("/api/bindings/learn").get_json()["learning"] is True
    app_module.EXTENSIONS.builtin.fire_trigger("osc_message", address="/go", value=1.0, **{"from": "10.0.0.9"})
    app_module.EXTENSIONS.builtin.fire_trigger("osc_message", address="/later")
    state = client.get("/api/bindings/learn").get_json()
    assert state["learning"] is False
    assert state["found"] == {"id": "osc_message", "match": {"address": "/go"}}
    client.post("/api/bindings/learn")
    client.delete("/api/bindings/learn")
    note(app_module)
    assert client.get("/api/bindings/learn").get_json()["found"] is None


def test_test_runs_the_action_without_the_trigger(editor, monkeypatch):
    client, app_module, blackouts = editor
    r = client.post("/api/bindings/test", json={"trigger": {"id": "midi_note", "match": {}},
                                                "action": {"id": "blackout", "values": {}}})
    assert r.status_code == 200 and r.get_json()["success"] and blackouts == [flash_limits.LOCAL]
    b = add(client)
    client.post("/api/bindings/test", json=b)
    assert client.get("/api/bindings").get_json()["bindings"][0]["last"]["count"] == 1

    # A value from the trigger: the one it last fired with.
    calls = []
    monkeypatch.setattr(app_module, "_binding_core_call", lambda *a: calls.append(a) or (True, ""))
    fader = {"trigger": {"id": "midi_control", "match": {"number": 7}},
             "action": {"id": "grand_master", "values": {"percent": {"from": "value", "scale": [0, 127, 0, 100]}}}}
    r = client.post("/api/bindings/test", json=fader)
    assert r.get_json()["success"] is False and "Say what level" in r.get_json()["error"]
    app_module._handle_midi_message("Pad", midi_engine.parse_midi_message([0xB0, 7, 127]))
    calls.clear()
    client.post("/api/bindings/test", json=fader)
    assert calls == [("POST", "/api/grand_master", {"percent": 100})]


def test_an_action_that_is_gone_is_marked_and_does_not_run(editor):
    client, app_module, blackouts = editor
    b = add(client)
    stored = json.loads(app_module.TRIGGERS_FILE.read_text())
    stored["bindings"][0]["action"] = {"id": "obs.mute", "values": {}}
    app_module.TRIGGERS_FILE.write_text(json.dumps(stored))
    listed = client.get("/api/bindings").get_json()["bindings"][0]
    assert listed["id"] == b["id"] and listed["missing"] == ["action"]
    note(app_module)
    assert blackouts == []
    assert "No action named obs.mute" in client.get("/api/bindings").get_json()["bindings"][0]["last"]["message"]


def test_bindings_are_in_a_show_snapshot_and_come_back_with_it(editor):
    client, app_module, _ = editor
    b = add(client)
    body = client.post("/api/snapshots", json={"name": "With triggers"}).get_json()
    assert body["success"], body
    file = body["snapshot"]["file"]
    manifest, files, err = show_snapshot.unpack((app_module.SNAPSHOT_DIR / file).read_bytes())
    assert err is None and "triggers.json" in show_snapshot.covers(manifest)
    assert json.loads(files["triggers.json"])["bindings"][0]["id"] == b["id"]

    client.delete(f"/api/bindings/{b['id']}")
    r = client.post(f"/api/snapshots/{file}/restore", json={"confirm": True})
    assert r.get_json()["success"], r.get_json()
    assert [x["id"] for x in client.get("/api/bindings").get_json()["bindings"]] == [b["id"]]


@pytest.fixture
def held(editor, monkeypatch):
    """As editor, with the runner's workers held until run, and the real
    re-check before each queued run."""
    client, app_module, blackouts = editor
    started = []
    monkeypatch.setattr(app_module, "_bindings_runner", trigger_bindings.Runner(
        started.append, app_module._run_bound_action, wanted=app_module._binding_still_wanted))

    def run():
        while started:
            started.pop(0)()
    return client, app_module, blackouts, run


def test_turning_a_binding_off_drops_its_waiting_firings(held, monkeypatch):
    client, app_module, _, run = held
    calls = []
    monkeypatch.setattr(app_module, "_binding_core_call", lambda *a: calls.append(a) or (True, ""))
    b = add(client, action={"id": "scene", "values": {"scene": "Warm"}})
    for _ in range(3):
        note(app_module)
    client.put(f"/api/bindings/{b['id']}", json={**b, "enabled": False})
    run()
    assert calls == []


def test_a_full_blackout_drops_firings_still_waiting(held, monkeypatch):
    client, app_module, _, run = held
    calls = []
    monkeypatch.setattr(app_module, "_binding_core_call", lambda *a: calls.append(a) or (True, ""))
    add(client, action={"id": "scene", "values": {"scene": "Warm"}})
    note(app_module)
    monkeypatch.setattr(app_module, "_blackout_seq", app_module._blackout_seq + 1)   # a blackout came in
    note(app_module)                    # pressed after it: runs
    run()
    assert len(calls) == 1


def test_saving_a_binding_needs_what_its_action_needs():
    import route_capabilities as rc
    assert rc.required("create_binding", "POST", {"action": {"id": "blackout"}}) == {rc.SHOW_EDIT, rc.SHOW_RUN}
    assert rc.required("update_binding", "PUT", {"action": {"id": "scene"}}) == {rc.SHOW_EDIT, rc.LOOK_RECALL}
    assert rc.DEVICE_ADMIN in rc.required("create_binding", "POST", {"action": {"id": "obs.mute"}})
    assert rc.required("test_binding", "POST", {"action": {"id": "grand_master"}}) == {rc.SHOW_RUN}
    assert rc.required("test_binding", "POST", "junk") == {rc.DEVICE_ADMIN}


def test_learn_strikes_an_extensions_secrets(editor, monkeypatch, tmp_path):
    import extensions as ext
    from flask import Flask
    client, app_module, _ = editor

    class EP:
        name, dist = "box", None

        @staticmethod
        def load():
            def register(ctx):
                ctx.add_setting("password", label="Password", type="secret")
                ctx.add_trigger("said", "Said", params=[{"id": "text"}])
                held["ctx"] = ctx
            return register
    held = {}
    registry = ext.load_all(Flask("scratch"), ext.Core(data_dir=tmp_path), {}, entry_points=[EP()])
    registry.core.triggers.listen(app_module._on_trigger_fired)
    monkeypatch.setattr(app_module, "EXTENSIONS", registry)
    assert client.put("/api/extensions/box/settings", json={"password": "correct-horse"}).get_json()["success"]
    client.post("/api/bindings/learn")
    held["ctx"].fire_trigger("said", text="pw is correct-horse")
    found = client.get("/api/bindings/learn").get_json()["found"]
    assert found["id"] == "box.said" and "correct-horse" not in json.dumps(found)
