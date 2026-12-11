"""Extension hooks through the real app: snapshot_saved and show_changed,
restore hooks, pre-show lines, ctx.snapshot and ctx.paths, GET
/api/show/running, /api/effects/tempo, latency_ping, extension Socket.IO
handlers and the Socket.IO origin check (docs/EXTENSIONS.md). The flash
owner count is tested with the flash routes."""
import queue

import extensions as ext
import pytest
from flask import Flask


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


class FakeEP:
    def __init__(self, name, obj):
        self.name, self._obj, self.dist = name, obj, None

    def load(self):
        return self._obj


@pytest.fixture
def client(flask_client, monkeypatch):
    client, _recorded = flask_client
    import app as app_module
    monkeypatch.setattr(app_module, "_preshow_system_facts",
                        lambda: {"power": None, "temp_c": None, "disk": None, "services": None, "wifi": None})
    monkeypatch.setattr(app_module, "_restart_qlc", lambda: {"success": True})
    for name in ("_clock_check", "_storage_check", "_snapshot_check"):
        monkeypatch.setattr(app_module, name, lambda: {"status": "ok", "detail": "stubbed"})
    monkeypatch.setattr(app_module, "_local_ipv4_addresses", lambda: ["10.0.0.5"])
    monkeypatch.setattr(app_module, "_preshow_walk", {"results": {}, "workspace": None})
    return client


@pytest.fixture
def events():
    """Collect what the server publishes, by type."""
    import app as app_module
    q = app_module.EVENT_BUS.subscribe()

    def drain(event_type=None):
        out = []
        while True:
            try:
                env = q.get_nowait()
            except queue.Empty:
                break
            if event_type is None or env["type"] == event_type:
                out.append(env["data"])
        return out
    yield drain
    app_module.EVENT_BUS.unsubscribe(q)


def _registry(monkeypatch, tmp_path, register):
    """Install one fake extension as app.EXTENSIONS, wired to the app's core
    hooks the way app.py wires them."""
    import app as app_module
    core = ext.Core(data_dir=tmp_path / "extensions", paths=app_module._extension_paths,
                    snapshot=app_module._extension_snapshot, clock_status=lambda: app_module._clock_check())
    reg = ext.load_all(Flask("ext-test"), core, {}, entry_points=[FakeEP("demo", register)])
    assert reg.get("demo").status == "loaded", reg.get("demo").error
    monkeypatch.setattr(app_module, "EXTENSIONS", reg)
    return reg.get("demo").context


# ---------------------------------------------------------------------------
# Snapshots and show_changed
# ---------------------------------------------------------------------------

def test_saving_a_snapshot_publishes_snapshot_saved(client, events):
    events()
    snap = _ok(client.post("/api/snapshots", json={"name": "Opening night", "note": "dress"}))["snapshot"]
    saved = events("snapshot_saved")
    assert saved == [{"file": snap["file"], "name": "Opening night", "note": "dress", "auto": False,
                      "uploaded": False, "timestamp": saved[0]["timestamp"]}]


def test_writing_show_files_publishes_show_changed(client, events):
    import xml.etree.ElementTree as ET

    import app as app_module
    events()
    app_module._save_palettes(app_module._load_palettes())
    app_module._save_groups({"Front": {"fixtures": [1]}})
    with app_module._WORKSPACE_LOCK:
        app_module._atomic_write_tree(ET.parse(app_module.WORKSPACE_PATH))
    app_module._write_show_state(app_module._show_state_now())       # not part of a snapshot
    assert [e["members"] for e in events("show_changed")] == [
        ["palettes.json"], ["fixture_groups.json"], ["workspace.qxw"]]


def test_routes_that_save_show_files_publish_show_changed(client, events):
    events()
    _ok(client.post("/api/groups", json={"name": "Back", "fixtures": [1]}))
    assert ["fixture_groups.json"] in [e["members"] for e in events("show_changed")]


def test_ctx_snapshot_keeps_nothing_unless_asked(client, events, monkeypatch, tmp_path):
    import app as app_module
    ctx = _registry(monkeypatch, tmp_path, lambda ctx: None)
    events()
    data = ctx.snapshot("Extension backup", "nightly")
    manifest, files, err = app_module.show_snapshot.unpack(data)
    assert err is None and manifest["name"] == "Extension backup" and "workspace.qxw" in files
    assert _ok(client.get("/api/snapshots"))["snapshots"] == []
    assert events("snapshot_saved") == []

    kept = ctx.snapshot("Kept backup", keep=True)
    listed = _ok(client.get("/api/snapshots"))["snapshots"]
    assert [s["name"] for s in listed] == ["Kept backup"]
    assert ctx.snapshot_bytes(listed[0]["file"]) == kept
    assert [e["file"] for e in events("snapshot_saved")] == [listed[0]["file"]]


def test_ctx_paths_follow_the_app(client, monkeypatch, tmp_path):
    import app as app_module
    import fixture_definitions
    ctx = _registry(monkeypatch, tmp_path, lambda ctx: None)
    paths = ctx.paths
    assert paths.snapshot_dir == app_module.SNAPSHOT_DIR
    assert paths.audio_dir == app_module.CUE_AUDIO_DIR
    assert paths.chat_db == app_module.CHAT_DB_PATH
    assert paths.user_fixtures_dir == fixture_definitions.USER_FIXTURE_DIR


def test_restore_runs_extension_hooks_before_qlc_restarts(client, events, monkeypatch, tmp_path):
    import app as app_module
    order = []
    monkeypatch.setattr(app_module, "_restart_qlc", lambda: order.append("restart") or {"success": True})

    def register(ctx):
        def hook(members, manifest):
            assert app_module.WORKSPACE_PATH.read_bytes() == members["workspace.qxw"]
            order.append(("hook", manifest["name"], "workspace.qxw" in members))

        def broken(members, manifest):
            raise OSError("no space")
        ctx.on_restore(hook)
        ctx.on_restore(broken)
    _registry(monkeypatch, tmp_path, register)

    snap = _ok(client.post("/api/snapshots", json={"name": "Restore me"}))["snapshot"]
    events()
    result = _ok(client.post(f"/api/snapshots/{snap['file']}/restore", json={"confirm": True}))
    assert order == [("hook", "Restore me", True), "restart"]
    assert [(r["extension"], r["ok"]) for r in result["extensions"]] == [("demo", True), ("demo", False)]
    changed = events("show_changed")
    assert len(changed) == 1 and "workspace.qxw" in changed[0]["members"]
    assert [e["auto"] for e in events("snapshot_saved")] == []   # the automatic one came before events()


def test_preshow_shows_extension_lines_as_warnings(client, monkeypatch, tmp_path):
    def register(ctx):
        ctx.add_preshow_check(lambda: ("fail", "No backup since Tuesday"), label="Backups")
    _registry(monkeypatch, tmp_path, register)
    report = _ok(client.get("/api/preshow"))
    line = next(c for c in report["checks"] if c["id"] == "ext-demo-1")
    assert line == {"id": "ext-demo-1", "label": "Backups", "status": "warn",
                    "detail": "No backup since Tuesday", "extension": "demo"}
    assert "Backups: No backup since Tuesday" in report["problems"]


def test_clock_status_is_the_clock_check(client, monkeypatch, tmp_path):
    ctx = _registry(monkeypatch, tmp_path, lambda ctx: None)
    assert ctx.clock_status() == {"status": "ok", "detail": "stubbed"}


# ---------------------------------------------------------------------------
# Is a show running?
# ---------------------------------------------------------------------------

def test_show_running(client, monkeypatch):
    import app as app_module
    assert _ok(client.get("/api/show/running")) == {"success": True, "running": False,
                                                    "cue_stack": None, "cue_lists": []}
    monkeypatch.setitem(app_module._active_cue_lists, 7, {"cue_list": {"id": 7}})
    assert _ok(client.get("/api/show/running"))["cue_lists"] == [7]
    monkeypatch.setattr(app_module, "_cue_stack_state", lambda: {
        "active": True, "stack": {"id": 1, "name": "Main"}, "current": {"id": "a", "number_text": "4"}})
    body = _ok(client.get("/api/show/running"))
    assert body["running"] and body["cue_stack"] == {"id": 1, "name": "Main", "cue": "4"}


# ---------------------------------------------------------------------------
# Tempo
# ---------------------------------------------------------------------------

def test_tempo_set_and_read(client, monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, "_fx_tap_bpm", None)
    monkeypatch.setattr(app_module, "_fx_tap_clock",
                        app_module.beat_clock.BeatClock(min_bpm=app_module.effects.MIN_BPM,
                                                        max_bpm=app_module.effects.MAX_BPM))
    idle = _ok(client.get("/api/effects/tempo"))
    assert idle["bpm"] is None and idle["last_beat_ms"] is None and idle["period_ms"] is None

    body = _ok(client.post("/api/effects/tempo", json={"bpm": 120, "phase": 0.5}))
    assert body["bpm"] == 120 and body["period_ms"] == 500
    # Half a beat in when it arrived: the last beat was ~250 ms before.
    assert 200 <= body["server_ms"] - body["last_beat_ms"] <= 500
    assert _ok(client.get("/api/effects"))["tap_bpm"] == 120

    body = _ok(client.post("/api/effects/tempo", json={"bpm": 90}))
    assert body["bpm"] == 90 and body["period_ms"] == pytest.approx(666.7, abs=0.1)
    assert "bpm must be" in _ok(client.post("/api/effects/tempo", json={"bpm": 900}), 400)["error"]
    assert "phase" in _ok(client.post("/api/effects/tempo", json={"bpm": 90, "phase": 2}), 400)["error"]


# ---------------------------------------------------------------------------
# Socket.IO: latency_ping, extension handlers, origins
# ---------------------------------------------------------------------------

def test_latency_ping_acks_at_once(client):
    import app as app_module
    sio = app_module.socketio.test_client(app_module.app)
    ack = sio.emit("latency_ping", {"t": 1234.5}, callback=True)
    assert ack["t"] == 1234.5 and isinstance(ack["server_ms"], int)
    assert sio.emit("latency_ping", callback=True)["t"] is None
    assert sio.emit("latency_ping", {"t": "x"}, callback=True)["t"] is None
    sio.disconnect()


def test_extension_socket_handler_answers_over_socketio(client, monkeypatch, tmp_path):
    import app as app_module

    def register(ctx):
        ctx.add_socket_handler("echo", lambda data: {"echo": data})
    core = ext.Core(data_dir=tmp_path / "extensions", socket_on=app_module.socketio.on_event)
    reg = ext.load_all(Flask("ext-test"), core, {}, entry_points=[FakeEP("sockdemo", register)])
    assert reg.get("sockdemo").status == "loaded"
    sio = app_module.socketio.test_client(app_module.app)
    assert sio.emit("ext.sockdemo.echo", {"n": 1}, callback=True) == {"echo": {"n": 1}}
    sio.disconnect()


@pytest.mark.parametrize("origin,host,ok", [
    ("http://lights.local:5000", "lights.local:5000", True),       # configured
    ("http://192.168.1.40:5000", "192.168.1.40:5000", True),       # the page's own host
    ("http://studio-pi:8080", "studio-pi:8080", True),
    ("http://192.168.1.40:5000", "192.168.1.41:5000", False),      # another host
    ("http://evil.example.com", "evil.example.com", False),        # a name this server doesn't answer to
    ("null", "192.168.1.40:5000", False),
    (None, "192.168.1.40:5000", True),                              # not a browser
])
def test_socket_origin(origin, host, ok):
    import app as app_module
    assert app_module._socket_origin_ok(origin, host, None, False, None, app_module._ALLOWED_ORIGINS) is ok


def test_socket_origin_refusal_names_the_origin(monkeypatch):
    import app as app_module
    logged = []
    monkeypatch.setattr(app_module, "_socket_refused_origins", set())
    monkeypatch.setattr(app_module.log, "warning", lambda event, **kw: logged.append((event, kw)))
    env = {"HTTP_HOST": "192.168.1.40:5000", "REMOTE_ADDR": "192.168.1.9"}
    assert app_module._socket_origin_allowed("http://192.168.1.40:5000", env)
    assert not app_module._socket_origin_allowed("http://other.example.com", env)
    assert not app_module._socket_origin_allowed("http://other.example.com", env)
    assert logged == [("socket_origin_refused", {
        "origin": "http://other.example.com", "host": "192.168.1.40:5000",
        "hint": "add the origin to LIGHTS_ALLOWED_ORIGINS in the server's .env"})]
