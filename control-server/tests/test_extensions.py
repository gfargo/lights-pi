"""Extension loader (extensions.py, docs/EXTENSIONS.md).

Entry points are faked, so nothing here depends on what is installed.
"""
import json
import sys
import types

import extensions as ext
import pytest
from flask import Blueprint, Flask, jsonify


class FakeDist:
    def __init__(self, name="pkg", version="1.0"):
        self.name, self.version = name, version


class FakeEP:
    """Just enough of importlib.metadata.EntryPoint."""

    def __init__(self, name, obj=None, error=None, dist=None):
        self.name, self._obj, self._error = name, obj, error
        self.dist = dist or FakeDist(f"lightspi-{name}")

    def load(self):
        if self._error is not None:
            raise self._error
        return self._obj


def _core(tmp_path, **kw):
    return ext.Core(data_dir=tmp_path / "extensions", **kw)


def _load(tmp_path, eps, env=None, **core_kw):
    app = Flask("test")
    reg = ext.load_all(app, _core(tmp_path, **core_kw), env or {}, entry_points=eps)
    return app, reg


def _hello(ctx):
    bp = Blueprint("hello", __name__)

    @bp.get("/ping")
    def ping():
        return jsonify(greeting=ctx.settings()["greeting"])

    ctx.add_blueprint(bp)
    ctx.add_panel("main", "Hello", "panel.js", hint="Says hello")
    ctx.add_setting("greeting", label="Greeting", default="Hello")
    ctx.add_flag("ready", True)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,enabled", [
    (None, True), ("", True), ("on", True), ("1", True),
    ("off", False), ("0", False), ("FALSE", False), (" no ", False), ("none", False),
])
def test_parse_env_switch(raw, enabled):
    env = {} if raw is None else {"LIGHTS_EXTENSIONS": raw}
    assert ext.parse_env(env)[0] is enabled


def test_parse_env_disabled_list():
    assert ext.parse_env({"LIGHTS_EXTENSIONS_DISABLED": " Hello, ,other "})[1] == {"hello", "other"}


@pytest.mark.parametrize("name,ok", [
    ("hello", True), ("a", True), ("my-ext_2", True), ("x" * 32, True),
    ("", False), ("Hello", False), ("2fast", False), ("a.b", False), ("a/b", False), ("x" * 33, False),
])
def test_valid_name(name, ok):
    assert ext.valid_name(name) is ok


def test_api_compatible():
    assert ext.api_compatible(ext.API_VERSION)
    assert not ext.api_compatible(ext.API_VERSION + 1)
    assert not ext.api_compatible("1")
    assert not ext.api_compatible(True)


def test_discover_sorts_and_survives_errors():
    eps = [FakeEP("b"), FakeEP("a")]
    assert [e.name for e in ext.discover(entry_points_fn=lambda group: eps)] == ["a", "b"]

    def boom(group):
        raise RuntimeError("broken metadata")
    assert ext.discover(entry_points_fn=boom) == []


# ---------------------------------------------------------------------------
# No extensions: the default
# ---------------------------------------------------------------------------

def test_nothing_installed_gives_an_empty_manifest(tmp_path):
    app, reg = _load(tmp_path, [])
    assert reg.manifest() == {"api_version": ext.API_VERSION, "enabled": True,
                              "extensions": [], "panels": [], "pages": [], "cue_fields": [], "flags": {}}
    assert not [r for r in app.url_map.iter_rules() if r.rule.startswith(ext.URL_PREFIX)]
    assert not (tmp_path / "extensions").exists()


def test_off_switch_loads_nothing(tmp_path):
    called = []
    _app, reg = _load(tmp_path, [FakeEP("hello", lambda ctx: called.append(1))],
                      env={"LIGHTS_EXTENSIONS": "off"})
    assert called == []
    assert reg.manifest()["enabled"] is False
    assert reg.manifest()["extensions"] == []


# ---------------------------------------------------------------------------
# A working extension
# ---------------------------------------------------------------------------

def test_loads_route_panel_setting_and_flag(tmp_path):
    app, reg = _load(tmp_path, [FakeEP("hello", _hello, dist=FakeDist("lightspi-hello", "0.1.0"))])
    rec = reg.get("hello")
    assert rec.status == ext.STATUS_LOADED and rec.error is None
    assert (rec.package, rec.version) == ("lightspi-hello", "0.1.0")

    r = app.test_client().get("/api/ext/hello/ping")
    assert r.status_code == 200 and r.get_json() == {"greeting": "Hello"}

    m = reg.manifest()
    assert m["panels"] == [{"id": "ext-hello-main", "extension": "hello", "title": "Hello",
                            "script": "/api/ext/hello/panel.js", "hint": "Says hello", "placement": "tab",
                            "api": "/api/ext/hello"}]
    assert m["flags"] == {"hello.ready": True}
    assert m["extensions"][0]["settings"][0]["key"] == "greeting"


def test_module_entry_point_and_api_declared_on_module(tmp_path):
    mod = types.ModuleType("fake_ext_mod")
    mod.LIGHTS_API = ext.API_VERSION
    mod.register = _hello
    _app, reg = _load(tmp_path, [FakeEP("hello", mod)])
    assert reg.get("hello").status == ext.STATUS_LOADED


def test_settings_update_persists_and_validates(tmp_path):
    app, reg = _load(tmp_path, [FakeEP("hello", _hello)])
    values, errors = reg.update_settings("hello", {"greeting": "Hi"})
    assert errors == [] and values == {"greeting": "Hi"}
    stored = json.loads((tmp_path / "extensions" / "hello.settings.json").read_text())
    assert stored == {"greeting": "Hi"}
    assert app.test_client().get("/api/ext/hello/ping").get_json() == {"greeting": "Hi"}

    values, errors = reg.update_settings("hello", {"greeting": 5, "nope": 1})
    assert values == {"greeting": "Hi"}
    assert any("greeting" in e for e in errors) and any("nope" in e for e in errors)
    assert reg.update_settings("missing", {}) is None


def test_flag_callable_is_evaluated_and_failing_one_reads_false(tmp_path):
    state = {"on": False}

    def register(ctx):
        ctx.add_flag("live", lambda: state["on"])
        ctx.add_flag("broken", lambda: 1 / 0)

    _app, reg = _load(tmp_path, [FakeEP("flags", register)])
    assert reg.flags() == {"flags.live": False, "flags.broken": False}
    state["on"] = True
    assert reg.flags()["flags.live"] is True


def test_context_facilities_reach_the_core(tmp_path):
    calls, hub = [], []
    core_kw = {
        "call_core": lambda method, path, body=None: calls.append((method, path, body)) or {"ok": True},
        "call_on_hub": lambda fn, *a, **k: hub.append(fn.__name__),
        "run_blocking": lambda fn, *a, **k: ("blocked", fn(*a, **k)),
    }
    seen = {}

    def register(ctx):
        seen["core"] = ctx.call_core("POST", "/api/blackout", {})
        ctx.call_on_hub(print)
        seen["blocking"] = ctx.run_blocking(lambda x: x * 2, 21)
        seen["dir"] = ctx.data_dir

    _app, reg = _load(tmp_path, [FakeEP("facil", register)], **core_kw)
    assert reg.get("facil").status == ext.STATUS_LOADED
    assert calls == [("POST", "/api/blackout", {})] and seen["core"] == {"ok": True}
    assert hub == ["print"]
    assert seen["blocking"] == ("blocked", 42)
    assert seen["dir"] == tmp_path / "extensions" / "facil" and seen["dir"].is_dir()


def test_panel_placements(tmp_path):
    seen = {}

    def register(ctx):
        seen["placements"] = ctx.placements
        ctx.add_panel("page", "Page", "page.js")
        ctx.add_panel("card", "Card", "card.js", placement="settings")
        ctx.add_panel("badge", "Badge", "badge.js", placement="header")

    _app, reg = _load(tmp_path, [FakeEP("places", register)])
    assert seen["placements"] == ("tab", "settings", "header")
    assert [(p["id"], p["placement"]) for p in reg.manifest()["panels"]] == [
        ("ext-places-page", "tab"), ("ext-places-card", "settings"), ("ext-places-badge", "header")]


def test_unknown_placement_fails_the_extension(tmp_path):
    _app, reg = _load(tmp_path, [FakeEP("places", lambda ctx: ctx.add_panel("a", "A", "a.js", placement="footer"))])
    record = reg.get("places")
    assert record.status == ext.STATUS_FAILED and "placement" in record.error


# ---------------------------------------------------------------------------
# Failures never escape, and never leave half an extension behind
# ---------------------------------------------------------------------------

def _good(ctx):
    bp = Blueprint("good", __name__)
    bp.add_url_rule("/ok", "ok", lambda: "ok")
    ctx.add_blueprint(bp)


@pytest.mark.parametrize("error", [ImportError("no module named x"), SyntaxError("bad"), SystemExit(3)])
def test_import_failure_is_recorded(tmp_path, error):
    app, reg = _load(tmp_path, [FakeEP("bad", error=error), FakeEP("good", _good)])
    bad = reg.get("bad")
    assert bad.status == ext.STATUS_FAILED and bad.error.startswith("import failed")
    assert app.test_client().get("/api/ext/good/ok").data == b"ok"


def test_register_raising_mounts_nothing(tmp_path):
    def register(ctx):
        _good(ctx)
        ctx.add_panel("p", "Panel", "p.js")
        raise RuntimeError("licence file unreadable")

    app, reg = _load(tmp_path, [FakeEP("half", register)])
    rec = reg.get("half")
    assert rec.status == ext.STATUS_FAILED
    assert "RuntimeError: licence file unreadable" in rec.error
    assert app.test_client().get("/api/ext/half/ok").status_code == 404
    assert reg.manifest()["panels"] == []


def test_keyboard_interrupt_is_not_swallowed(tmp_path):
    def register(ctx):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _load(tmp_path, [FakeEP("stop", register)])


def test_wrong_api_version_is_refused(tmp_path):
    called = []

    def register(ctx):
        called.append(1)
    register.LIGHTS_API = ext.API_VERSION + 1

    _app, reg = _load(tmp_path, [FakeEP("future", register)])
    assert called == []
    assert "extension API" in reg.get("future").error


def test_not_callable_entry_point(tmp_path):
    _app, reg = _load(tmp_path, [FakeEP("odd", types.ModuleType("no_register"))])
    assert reg.get("odd").status == ext.STATUS_FAILED


def test_duplicate_and_invalid_names(tmp_path):
    _app, reg = _load(tmp_path, [FakeEP("dup", _good), FakeEP("dup", _good), FakeEP("Bad.Name", _good)])
    statuses = [(r.name, r.status) for r in reg.records]
    assert statuses.count(("dup", ext.STATUS_LOADED)) == 1
    assert ("dup", ext.STATUS_FAILED) in statuses
    assert ("bad.name", ext.STATUS_FAILED) in statuses


def test_names_that_map_to_the_same_blueprint(tmp_path):
    app, reg = _load(tmp_path, [FakeEP("a-b", _good), FakeEP("a_b", _good)])
    assert [r.status for r in reg.records] == [ext.STATUS_LOADED, ext.STATUS_FAILED]
    assert app.test_client().get("/api/ext/a_b/ok").status_code == 404


def test_disabled_by_name(tmp_path):
    called = []
    _app, reg = _load(tmp_path, [FakeEP("hello", lambda ctx: called.append(1))],
                      env={"LIGHTS_EXTENSIONS_DISABLED": "hello"})
    assert called == [] and reg.get("hello").status == ext.STATUS_DISABLED


def test_blueprint_clash_fails_the_whole_extension(tmp_path):
    def register(ctx):
        _good(ctx)
        ctx.add_blueprint(Blueprint("good", __name__))  # same name twice

    app, reg = _load(tmp_path, [FakeEP("clash", register)])
    assert reg.get("clash").status == ext.STATUS_FAILED
    assert "could not mount" in reg.get("clash").error
    assert app.test_client().get("/api/ext/clash/ok").status_code == 404


def test_route_error_stays_in_its_route(tmp_path):
    def register(ctx):
        bp = Blueprint("err", __name__)
        bp.add_url_rule("/boom", "boom", lambda: 1 / 0)
        ctx.add_blueprint(bp)

    app, _reg = _load(tmp_path, [FakeEP("err", register), FakeEP("good", _good)])
    client = app.test_client()
    assert client.get("/api/ext/err/boom").status_code == 500
    assert client.get("/api/ext/good/ok").status_code == 200


@pytest.mark.parametrize("declare", [
    lambda ctx: ctx.add_panel("Bad Id", "T", "p.js"),
    lambda ctx: ctx.add_panel("p", "", "p.js"),
    lambda ctx: ctx.add_panel("p", "T", "https://evil.example/p.js"),
    lambda ctx: ctx.add_panel("p", "T", "//evil.example/p.js"),
    lambda ctx: ctx.add_panel("p", "T", "../other/p.js"),
    lambda ctx: ctx.add_panel("p", "T", "/api/ext/other/p.js"),
    lambda ctx: ctx.add_panel("p", "T", "/static/x.js"),
    lambda ctx: ctx.add_setting("k", label="K", type="list"),
    lambda ctx: ctx.add_setting("k", label="K", type="bool", default="yes"),
    lambda ctx: ctx.add_flag("Not ok", True),
    lambda ctx: ctx.add_service("svc", "not callable"),
    lambda ctx: ctx.add_blueprint(object()),
])
def test_invalid_declarations_fail_the_extension(tmp_path, declare):
    _app, reg = _load(tmp_path, [FakeEP("x", declare)])
    rec = reg.get("x")
    assert rec.status == ext.STATUS_FAILED and "ExtensionError" in rec.error


def test_panel_script_absolute_path_under_own_prefix(tmp_path):
    _app, reg = _load(tmp_path, [FakeEP("x", lambda ctx: ctx.add_panel("p", "T", "/api/ext/x/ui/p.js"))])
    assert reg.manifest()["panels"][0]["script"] == "/api/ext/x/ui/p.js"


def _with_page(ctx):
    ctx.add_page("show", "Show", lambda: "<!doctype html><title>Show</title>", hint="Busk the rig")


def test_page_is_served_and_listed(tmp_path):
    app, reg = _load(tmp_path, [FakeEP("busk", _with_page)])
    r = app.test_client().get("/ext/busk/show")
    assert r.status_code == 200 and b"<title>Show</title>" in r.data
    assert app.test_client().post("/ext/busk/show").status_code == 405
    assert reg.manifest()["pages"] == [{"id": "show", "extension": "busk", "title": "Show",
                                        "path": "/ext/busk/show", "hint": "Busk the rig",
                                        "api": "/api/ext/busk"}]
    assert reg.manifest()["extensions"][0]["pages"] == ["/ext/busk/show"]
    assert reg.manifest()["panels"] == []


def test_pages_and_blueprints_together(tmp_path):
    def register(ctx):
        _good(ctx)
        _with_page(ctx)
        ctx.add_page("kiosk-view", "Kiosk", lambda: "kiosk")

    app, reg = _load(tmp_path, [FakeEP("both", register)])
    client = app.test_client()
    assert reg.get("both").status == ext.STATUS_LOADED
    assert client.get("/api/ext/both/ok").status_code == 200
    assert client.get("/ext/both/show").status_code == 200
    assert client.get("/ext/both/kiosk-view").data == b"kiosk"
    assert client.get("/ext/both/missing").status_code == 404


def test_failed_extension_serves_no_pages(tmp_path):
    def register(ctx):
        _with_page(ctx)
        raise RuntimeError("nope")

    app, reg = _load(tmp_path, [FakeEP("busk", register)])
    assert reg.get("busk").status == ext.STATUS_FAILED
    assert app.test_client().get("/ext/busk/show").status_code == 404
    assert reg.manifest()["pages"] == []


@pytest.mark.parametrize("declare", [
    lambda ctx: ctx.add_page("Bad Id", "T", lambda: ""),
    lambda ctx: ctx.add_page("p", "", lambda: ""),
    lambda ctx: ctx.add_page("p", "T", "not callable"),
    lambda ctx: (ctx.add_page("a-b", "T", lambda: ""), ctx.add_page("a_b", "T", lambda: "")),
])
def test_invalid_pages_fail_the_extension(tmp_path, declare):
    app, reg = _load(tmp_path, [FakeEP("x", declare)])
    rec = reg.get("x")
    assert rec.status == ext.STATUS_FAILED and "ExtensionError" in rec.error
    assert not [r for r in app.url_map.iter_rules() if r.rule.startswith(ext.PAGE_PREFIX + "/")]


def test_slow_register_is_logged(tmp_path, monkeypatch):
    events = []

    class Log:
        def warning(self, event, **kw):
            events.append(event)

        def info(self, event, **kw):
            pass

    monkeypatch.setattr(ext, "SLOW_REGISTER_S", -1)
    _load(tmp_path, [FakeEP("slow", _good)], log=Log())
    assert "extension_register_slow" in events


# ---------------------------------------------------------------------------
# Services
# ---------------------------------------------------------------------------

def _run_now(fn, name):
    fn()


def test_services_start_once_on_the_right_spawner(tmp_path):
    ran, spawned = [], []

    def register(ctx):
        ctx.add_service("green", lambda: ran.append("green"))
        ctx.add_service("native", lambda: ran.append("native"), native=True)

    _app, reg = _load(tmp_path, [FakeEP("svc", register)])

    def spawn(fn, name):
        spawned.append(("green", name))
        fn()

    def spawn_native(fn, name):
        spawned.append(("native", name))
        fn()

    assert reg.start_services(spawn, spawn_native) == 2
    assert spawned == [("green", "ext-svc-green"), ("native", "ext-svc-native")]
    assert ran == ["green", "native"]
    assert [s["status"] for s in reg.manifest()["extensions"][0]["services"]] == ["stopped", "stopped"]
    assert reg.start_services(spawn, spawn_native) == 0  # only once


def test_failing_service_is_recorded_and_logged_through_the_hub(tmp_path):
    hub = []

    def register(ctx):
        ctx.add_service("crash", lambda: 1 / 0)

    _app, reg = _load(tmp_path, [FakeEP("svc", register)],
                      call_on_hub=lambda fn, *a, **k: hub.append(k.get("service")))
    reg.start_services(_run_now, _run_now)
    svc = reg.manifest()["extensions"][0]["services"][0]
    assert svc["status"] == "failed" and "ZeroDivisionError" in svc["error"]
    assert hub == ["crash"]


def test_spawn_failure_is_recorded(tmp_path):
    def register(ctx):
        ctx.add_service("svc", lambda: None)

    _app, reg = _load(tmp_path, [FakeEP("svc", register)])

    def no_threads(fn, name):
        raise RuntimeError("can't start new thread")

    assert reg.start_services(no_threads, no_threads) == 0
    assert reg.manifest()["extensions"][0]["services"][0]["status"] == "failed"


def test_failed_extension_services_never_start(tmp_path):
    ran = []

    def register(ctx):
        ctx.add_service("svc", lambda: ran.append(1))
        raise RuntimeError("nope")

    _app, reg = _load(tmp_path, [FakeEP("svc", register)])
    assert reg.start_services(_run_now, _run_now) == 0 and ran == []


# ---------------------------------------------------------------------------
# Settings helpers (pure)
# ---------------------------------------------------------------------------

def test_coerce_setting():
    s = ext.Setting
    assert ext.coerce_setting(s("a", "A", "bool"), True) is True
    assert ext.coerce_setting(s("a", "A", "number"), 2.5) == 2.5
    for bad_type, value in [("bool", 1), ("number", True), ("number", float("nan")), ("number", "3"),
                            ("number", 10 ** 400), ("number", -(10 ** 400)),
                            ("string", 3), ("string", "x" * (ext.MAX_STRING_SETTING + 1))]:
        with pytest.raises(ValueError):
            ext.coerce_setting(s("a", "A", bad_type), value)


def test_merge_settings_drops_values_that_no_longer_fit():
    schema = [ext.Setting("a", "A", "number", 1), ext.Setting("b", "B", "string", "x")]
    assert ext.merge_settings(schema, {"a": "not a number", "b": "kept", "old": 1}) == {"a": 1, "b": "kept"}
    assert ext.merge_settings(schema, None) == {"a": 1, "b": "x"}
    assert ext.merge_settings(schema, ["not", "a", "dict"]) == {"a": 1, "b": "x"}


def test_apply_settings_update_is_all_or_nothing():
    schema = [ext.Setting("a", "A", "number", 1), ext.Setting("b", "B", "bool", False)]
    new, errors = ext.apply_settings_update(schema, {"a": 1, "b": False}, {"a": 2, "b": "yes"})
    assert new == {"a": 1, "b": False} and len(errors) == 1
    new, errors = ext.apply_settings_update(schema, {"a": 1, "b": False}, [1])
    assert errors


def test_corrupt_settings_file_falls_back_to_defaults(tmp_path):
    _app, reg = _load(tmp_path, [FakeEP("hello", _hello)])
    path = tmp_path / "extensions" / "hello.settings.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    assert reg.settings("hello")[1] == {"greeting": "Hello"}


# ---------------------------------------------------------------------------
# The example in examples/hello-extension loads through the same path
# ---------------------------------------------------------------------------

def test_example_extension_loads(tmp_path, monkeypatch):
    from pathlib import Path

    example = Path(__file__).resolve().parents[2] / "examples" / "hello-extension"
    monkeypatch.syspath_prepend(str(example))
    sys.modules.pop("lightspi_hello", None)
    import lightspi_hello

    core_calls = []
    sockets = {}
    app, reg = _load(tmp_path, [FakeEP("hello", lightspi_hello.register)],
                     call_core=lambda m, p, b=None: core_calls.append(p) or {"scenes": [{"id": 1}, {"id": 2}]},
                     socket_on=sockets.__setitem__)
    assert reg.get("hello").status == ext.STATUS_LOADED, reg.get("hello").error
    assert sockets["ext.hello.greet"]({"name": "Sam"}) == {"greeting": "Hello, Sam"}
    assert [(c["label"], c["status"]) for c in reg.preshow_lines()] == [("Hello", "ok")]
    client = app.test_client()
    assert [(f["label"], f["options"]) for f in reg.manifest()["cue_fields"]] == [
        ("Greet on GO", "/api/ext/hello/names")]
    assert client.get("/api/ext/hello/names").get_json() == {"options": ["Sam", "Alex"]}

    body = client.get("/api/ext/hello/ping").get_json()
    assert body["greeting"] == "Hello" and body["scenes"] == 2
    view = reg.connections_view()
    door = view["connections"][0]
    assert (door["id"], door["state"], door["detail"]) == ("hello.door", "connected", "Says 'Hello'")
    assert door["received"][0]["text"] == "ping" and door["sent"][0]["text"] == "Hello, Sam"
    assert view["triggers"][0]["last"]["values"] == {"name": "Sam"}
    assert [a["id"] for a in view["actions"]] == ["hello.greet"]
    assert core_calls == ["/api/scenes"]

    panel = reg.manifest()["panels"][0]
    js = client.get(panel["script"])
    assert js.status_code == 200 and js.mimetype == "text/javascript"
    assert b"export async function mount" in js.data


# ---------------------------------------------------------------------------
# Accent
# ---------------------------------------------------------------------------

def _norm(value):
    return value.lower() if isinstance(value, str) and value.startswith("#") else None


def test_no_accent_without_a_provider(tmp_path):
    _app, reg = _load(tmp_path, [FakeEP("hello", _hello)])
    assert reg.accent(_norm) is None
    assert reg.manifest()["extensions"][0]["accent"] is False


def test_accent_provider_is_asked_each_time(tmp_path):
    state = {"colour": None}
    _app, reg = _load(tmp_path, [FakeEP("x", lambda ctx: ctx.add_accent(lambda: state["colour"]))])
    assert reg.accent(_norm) is None
    state["colour"] = "#A862EA"
    assert reg.accent(_norm) == "#a862ea"
    assert reg.manifest()["extensions"][0]["accent"] is True


def test_accent_first_usable_wins_and_failures_are_skipped(tmp_path):
    logged = []

    class Log:
        def warning(self, event, **kw):
            logged.append((event, kw["extension"]))

    eps = [FakeEP("a", lambda ctx: ctx.add_accent(lambda: 1 / 0)),
           FakeEP("b", lambda ctx: ctx.add_accent(lambda: "not a colour")),
           FakeEP("c", lambda ctx: ctx.add_accent(lambda: "#2881fb")),
           FakeEP("d", lambda ctx: ctx.add_accent(lambda: "#ff0000"))]
    _app, reg = _load(tmp_path, eps, log=Log())
    assert reg.accent(_norm) == "#2881fb"
    assert reg.accent(_norm) == "#2881fb"
    assert logged == [("extension_accent_failed", "a")]       # once, not per page


@pytest.mark.parametrize("declare", [
    lambda ctx: ctx.add_accent("#ff0000"),
    lambda ctx: (ctx.add_accent(lambda: None), ctx.add_accent(lambda: None)),
])
def test_bad_accent_declarations_fail_the_extension(tmp_path, declare):
    _app, reg = _load(tmp_path, [FakeEP("x", declare)])
    assert reg.get("x").status == ext.STATUS_FAILED


# ---------------------------------------------------------------------------
# Cue editor fields
# ---------------------------------------------------------------------------

def test_cue_fields_are_listed_in_the_manifest(tmp_path):
    def register(ctx):
        ctx.add_cue_field("scene", "  OBS   scene ", type="choice", options="scenes", short="OBS",
                          help="Switches on GO")
        ctx.add_cue_field("memo", "Memo")

    _app, reg = _load(tmp_path, [FakeEP("cam", register)])
    assert reg.get("cam").status == ext.STATUS_LOADED, reg.get("cam").error
    assert reg.manifest()["cue_fields"] == [
        {"field": "scene", "extension": "cam", "label": "OBS scene", "type": "choice", "short": "OBS",
         "options": "/api/ext/cam/scenes", "help": "Switches on GO"},
        {"field": "memo", "extension": "cam", "label": "Memo", "type": "text", "short": "Memo",
         "options": None, "help": ""},
    ]


def test_a_hidden_or_broken_cue_field_is_left_out(tmp_path):
    shown = {"on": False}

    def register(ctx):
        ctx.add_cue_field("a", "A", visible=lambda: shown["on"])
        ctx.add_cue_field("b", "B", visible=lambda: 1 / 0)

    _app, reg = _load(tmp_path, [FakeEP("x", register)])
    assert reg.manifest()["cue_fields"] == []
    shown["on"] = True
    assert [f["field"] for f in reg.manifest()["cue_fields"]] == ["a"]


@pytest.mark.parametrize("args,kwargs", [
    (("Bad Id", "L"), {}),
    (("__proto__", "L"), {}),
    (("a", "  "), {}),
    (("a", "L"), {"type": "number"}),
    (("a", "L"), {"type": "choice"}),
    (("a", "L"), {"options": "scenes"}),
    (("a", "L"), {"type": "choice", "options": "https://elsewhere.example/x"}),
    (("a", "L"), {"type": "choice", "options": "/api/scenes"}),
    (("a", "L"), {"type": "choice", "options": "../scenes"}),
    (("a", "L"), {"visible": True}),
])
def test_bad_cue_fields_fail_the_extension(tmp_path, args, kwargs):
    _app, reg = _load(tmp_path, [FakeEP("x", lambda ctx: ctx.add_cue_field(*args, **kwargs))])
    assert reg.get("x").status == ext.STATUS_FAILED
    assert reg.manifest()["cue_fields"] == []


def test_a_cue_field_declared_twice_fails(tmp_path):
    def register(ctx):
        ctx.add_cue_field("a", "A")
        ctx.add_cue_field("a", "A again")

    _app, reg = _load(tmp_path, [FakeEP("x", register)])
    assert reg.get("x").status == ext.STATUS_FAILED
