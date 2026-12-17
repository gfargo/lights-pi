"""Connections, triggers and actions: the pure half (connections.py) and the
extension calls that declare them (extensions.py, docs/EXTENSIONS.md).
"""
import json
import math
from fractions import Fraction

import connections as conn
import extensions as ext
import pytest
from flask import Flask


class FakeEP:
    def __init__(self, name, obj):
        self.name, self._obj, self.dist = name, obj, None

    def load(self):
        return self._obj


class Log:
    def __init__(self):
        self.lines = []

    def __getattr__(self, level):
        return lambda event, **kw: self.lines.append((level, event, kw))


def _load(tmp_path, register, **core_kw):
    """(registry, context) with *register* loaded as the extension "demo"."""
    core = ext.Core(data_dir=tmp_path / "extensions", **core_kw)
    reg = ext.load_all(Flask("test"), core, {}, entry_points=[FakeEP("demo", register)])
    rec = reg.get("demo")
    assert rec.status == ext.STATUS_LOADED, rec.error
    return reg, rec.context


def _card(reg, cid="demo.box"):
    return next(c for c in reg.connections_view()["connections"] if c["id"] == cid)


# ---------------------------------------------------------------------------
# Parameters and values
# ---------------------------------------------------------------------------

def test_params_are_normalised():
    assert [p.to_json() for p in conn.parse_params([{"id": "n", "type": "number", "label": "  A   number "},
                                                    {"id": "who"}])] == [
        {"id": "n", "label": "A number", "type": "number"}, {"id": "who", "label": "who", "type": "text"}]
    assert conn.parse_params(None) == ()


@pytest.mark.parametrize("params", [
    "name", {"id": "name"}, [["name"]], [{"id": "Name"}], [{"id": ""}], [{"label": "x"}], [{"id": 3}],
    [{"id": "a"}, {"id": "a"}], [{"id": "a", "type": "colour"}], [{"id": "a", "options": []}],
    [{"id": f"p{i}"} for i in range(conn.MAX_PARAMS + 1)],
])
def test_bad_params_are_refused(params):
    with pytest.raises(ValueError):
        conn.parse_params(params)


PARAMS = conn.parse_params([{"id": "t"}, {"id": "n", "type": "number"}, {"id": "b", "type": "bool"}])


def test_values_are_checked_and_none_is_left_out():
    assert conn.clean_values(PARAMS, {"t": "x", "n": 1.5, "b": False}) == {"t": "x", "n": 1.5, "b": False}
    assert conn.clean_values(PARAMS, {"t": None, "n": 2}) == {"n": 2}
    # Any real number comes out as one JSON can hold.
    assert json.dumps(conn.clean_values(PARAMS, {"n": Fraction(1, 2)})) == '{"n": 0.5}'
    assert len(conn.clean_values(PARAMS, {"t": "x" * 5000})["t"]) == conn.MAX_RAW


@pytest.mark.parametrize("values", [
    {"other": 1}, {"t": 1}, {"n": "1"}, {"n": True}, {"n": math.nan}, {"n": math.inf}, {"n": 10 ** 400},
    {"b": 1}, {"t": ["x"]},
])
def test_bad_values_are_refused(values):
    with pytest.raises(ValueError):
        conn.clean_values(PARAMS, values)


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------

def test_log_keeps_the_last_ten_newest_first():
    log = conn.MessageLog()
    for i in range(12):
        log.add(str(i), at=i)
    assert [m["text"] for m in log.to_json()] == [str(i) for i in range(11, 1, -1)]
    assert log.to_json()[0] == {"at": 11, "text": "11", "note": "", "ok": True, "count": 1}


def test_a_fader_takes_one_line():
    log = conn.MessageLog()
    log.add("note", at=0)
    for i in range(50):
        log.add(f"a={i}", at=i, key="a")
        log.add(f"b={i}", at=i, key="b")      # two faders at once still take a line each
    assert [(m["text"], m["count"]) for m in log.to_json()] == [("b=49", 50), ("a=49", 50), ("note", 1)]


def test_messages_are_shown_as_one_short_line():
    log = conn.MessageLog()
    log.add("a\n  b\t" + "x" * 900, at=0)
    text = log.to_json()[0]["text"]
    assert text.startswith("a b x") and len(text) == conn.MAX_TEXT and text.endswith("…")


def test_raw_text_survives_a_broken_str():
    class Broken:
        def __str__(self):
            raise RuntimeError("no")
    assert conn.raw_text(Broken()) == "(unreadable: RuntimeError)"


# ---------------------------------------------------------------------------
# What a status and a pairing may answer
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("result,expected", [
    ("connected", ("connected", "")),
    (("waiting", "Looking"), ("waiting", "Looking")),
    (["off", None], ("off", "")),
    ({"state": "error", "detail": 5}, ("error", "5")),
])
def test_read_status(result, expected):
    assert conn.read_status(result) == expected


@pytest.mark.parametrize("result", [None, "up", ("up", "x"), {}, 3, (["connected"], "x"), ("connected", "a", "b")])
def test_unreadable_status_is_an_error_that_says_so(result):
    state, detail = conn.read_status(result)
    assert state == "error" and "connected" in detail


@pytest.mark.parametrize("result,expected", [
    ((True, "Paired"), (True, "Paired")), ({"ok": False, "message": "Press the button"}, (False, "Press the button")),
    (None, (False, "The pairing gave no answer")), ("yes", (False, "The pairing gave no answer")),
    (("ok", "x"), (False, "The pairing gave no answer")),
])
def test_read_pair_result(result, expected):
    assert conn.read_pair_result(result) == expected


# ---------------------------------------------------------------------------
# Built-in MIDI and OSC
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("args,state,detail", [
    ((False, []), "off", "python-rtmidi"),
    ((True, []), "waiting", "No controller"),
    ((True, ["nanoKONTROL2"]), "connected", "nanoKONTROL2"),
    ((True, list("abcde")), "connected", "a, b, c and 2 more"),
    ((True, ["a"], "no sequencer"), "error", "no sequencer"),
])
def test_midi_status(args, state, detail):
    got = conn.midi_status(*args)
    assert got[0] == state and detail in got[1]


def test_midi_messages_read_as_on_the_controller():
    base = {"channel": 0, "number": 21, "value": 64}
    assert conn.midi_message({**base, "type": "cc"}) == ("CC 21 ch 1 = 64", "cc:1:21")
    assert conn.midi_message({**base, "type": "note_on"}) == ("Note 21 ch 1 on, velocity 64", None)
    assert conn.midi_message({**base, "type": "note_off"}) == ("Note 21 ch 1 off", None)


@pytest.mark.parametrize("args,state", [
    ((False, True, False, 8000, 0), "off"), ((True, False, False, 8000, 0), "off"),
    ((True, True, False, 8000, 0), "error"), ((True, True, True, 8000, 0), "waiting"),
    ((True, True, True, 8000, 2), "connected"),
])
def test_osc_status(args, state):
    assert conn.osc_status(*args)[0] == state


def test_osc_received():
    ok = {"ok": True, "action": "set_master"}
    assert conn.osc_received("10.0.0.2", "/master", (0.33333334,), ok) == {
        "text": "/master 0.3333", "note": "10.0.0.2 · set master", "ok": True, "key": "10.0.0.2 /master"}
    press = conn.osc_received("10.0.0.2", "/blackout", (), {"ok": True, "action": "blackout"})
    assert press["text"] == "/blackout" and press["key"] is None
    bad = conn.osc_received(None, "/nope", (1,), {"ok": False, "error": "unknown address: /nope"})
    assert not bad["ok"] and bad["note"] == "unknown address: /nope" and bad["key"] is None


def test_osc_sent():
    assert conn.osc_sent(("10.0.0.2", 9000), "/scene/3", 1.0) == {
        "text": "/scene/3 1", "note": "10.0.0.2:9000", "ok": True, "key": None}
    failed = conn.osc_sent(("10.0.0.2", 9000), "/master", 0.5, "no route")
    assert not failed["ok"] and "no route" in failed["note"] and failed["key"]


@pytest.mark.parametrize("args,value,text", [
    ((), None, None), ((0.5, "x"), 0.5, None), (("intro",), None, "intro"), ((True,), None, None),
    ((math.nan,), None, None),
])
def test_osc_values(args, value, text):
    got = conn.osc_values("/a", args, "10.0.0.2")
    assert got == {"address": "/a", "value": value, "text": text, "from": "10.0.0.2"}


# ---------------------------------------------------------------------------
# Declaring them
# ---------------------------------------------------------------------------

def test_declared_and_listed(tmp_path):
    def register(ctx):
        ctx.add_setting("host", label="Host")
        ctx.add_connection("box", "  The   box ", status=lambda: ("connected", "v2"), settings=["host"])
        ctx.add_connection("bare", "Bare")
        ctx.add_trigger("hit", "Hit", params=[{"id": "n", "type": "number"}], connection="box")
        ctx.add_action("cut", "Cut", run=lambda values: None)

    reg, _ctx = _load(tmp_path, register)
    view = reg.connections_view()
    assert view["connections"] == [
        {"id": "demo.box", "extension": "demo", "title": "The box", "state": "connected", "detail": "v2",
         "received": [], "sent": [], "settings": ["host"], "can_pair": False},
        {"id": "demo.bare", "extension": "demo", "title": "Bare", "state": "unknown", "detail": "",
         "received": [], "sent": [], "settings": [], "can_pair": False}]
    assert view["triggers"] == [
        {"id": "demo.hit", "extension": "demo", "connection": "demo.box", "label": "Hit",
         "params": [{"id": "n", "label": "n", "type": "number"}], "count": 0, "last": None}]
    assert view["actions"] == [
        {"id": "demo.cut", "extension": "demo", "connection": None, "label": "Cut", "params": []}]
    manifest = reg.manifest()["extensions"][0]
    assert manifest["connections"] == ["demo.box", "demo.bare"]
    assert manifest["triggers"] == ["demo.hit"] and manifest["actions"] == ["demo.cut"]


@pytest.mark.parametrize("declare,says", [
    (lambda c: c.add_connection("Bad Id", "x"), "bad connection id"),
    (lambda c: c.add_connection("a.b", "x"), "bad connection id"),
    (lambda c: c.add_connection(None, "x"), "bad connection id"),
    (lambda c: c.add_connection("a", "  "), "title"),
    (lambda c: c.add_connection("a", "A", status="connected"), "status="),
    (lambda c: c.add_connection("a", "A", pair=True), "pair="),
    (lambda c: c.add_connection("a", "A", settings=["host"]), "add_setting"),
    (lambda c: (c.add_connection("a", "A"), c.add_connection("a", "B")), "twice"),
    (lambda c: c.add_trigger("", "x"), "bad trigger id"),
    (lambda c: c.add_trigger("a", ""), "label"),
    (lambda c: c.add_trigger("a", "A", params=[{"id": "X"}]), "bad param id"),
    (lambda c: c.add_trigger("a", "A", params=5), "iterable"),
    (lambda c: c.add_trigger("a", "A", connection="b"), "no connection"),
    (lambda c: (c.add_trigger("a", "A"), c.add_trigger("a", "A")), "twice"),
    (lambda c: c.add_action("a", "A", run=None), "run="),
    (lambda c: c.add_action("a", "A", run=print, connection="b"), "no connection"),
    (lambda c: (c.add_action("a", "A", run=print), c.add_action("a", "A", run=print)), "twice"),
    (lambda c: (c.add_trigger("a", "A"), c.fire_trigger("a")), "after register"),
    (lambda c: c.add_setting("pw", label="PW", type="secret", default="x"), "secret"),
])
def test_a_bad_declaration_fails_the_extension_not_the_server(tmp_path, declare, says):
    reg = ext.load_all(Flask("test"), ext.Core(data_dir=tmp_path), {}, entry_points=[FakeEP("demo", declare)])
    assert reg.get("demo").status == ext.STATUS_FAILED
    assert says in reg.get("demo").error
    assert reg.connections_view() == {"connections": [], "triggers": [], "actions": []}


def test_built_in_ones_use_the_same_calls_and_come_first(tmp_path):
    reg, _ctx = _load(tmp_path, lambda ctx: ctx.add_connection("midi", "Mine"))
    handle = reg.builtin.add_connection("midi", "MIDI", status=lambda: "waiting")
    reg.builtin.add_trigger("note", "Note", connection="midi")
    handle.received("hello")
    reg.builtin.fire_trigger("note")
    view = reg.connections_view()
    assert [(c["id"], c["extension"], c["title"]) for c in view["connections"]] == [
        ("midi", None, "MIDI"), ("demo.midi", "demo", "Mine")]
    assert view["connections"][0]["received"][0]["text"] == "hello"
    assert view["triggers"][0]["connection"] == "midi" and view["triggers"][0]["count"] == 1
    assert [e["name"] for e in reg.manifest()["extensions"]] == ["demo"]


def test_unloading_takes_them_off_the_page(tmp_path):
    heard = []
    hook = conn.TriggerHook()
    hook.listen(heard.append)

    def register(ctx):
        ctx.add_connection("box", "Box")
        ctx.add_trigger("hit", "Hit")

    reg, ctx = _load(tmp_path, register, triggers=hook)
    reg.unload("demo")
    ctx.fire_trigger("hit")         # its service may still be running
    assert heard == []
    assert reg.connections_view() == {"connections": [], "triggers": [], "actions": []}


# ---------------------------------------------------------------------------
# Messages and triggers once loaded
# ---------------------------------------------------------------------------

def test_messages_go_through_the_hub(tmp_path):
    queued = []
    held = {}
    reg, _ctx = _load(tmp_path, lambda ctx: held.update(box=ctx.add_connection("box", "Box")),
                      call_on_hub=lambda fn, *a, **kw: queued.append(lambda: fn(*a, **kw)))
    held["box"].received("in", note="from A", key="k")
    held["box"].sent({"cmd": 1}, ok=False)
    assert _card(reg)["received"] == []         # nothing is touched on the caller's thread
    for call in queued:
        call()
    card = _card(reg)
    assert card["received"][0]["text"] == "in" and card["received"][0]["note"] == "from A"
    assert card["sent"][0]["text"] == "{'cmd': 1}" and card["sent"][0]["ok"] is False


def test_fired_trigger_is_recorded_and_published(tmp_path):
    heard, hook, log = [], conn.TriggerHook(), Log()

    def broken(event):
        event["values"]["n"] = "changed"        # its own copy
        raise RuntimeError("listener boom")
    hook.listen(broken)
    stop = hook.listen(heard.append)

    _reg, ctx = _load(tmp_path, lambda c: c.add_trigger("hit", "Hit", params=[{"id": "n", "type": "number"},
                                                                            {"id": "id"}]),
                      triggers=hook, log=log)
    ctx.fire_trigger("hit", n=1, id="a")        # a value may be called "id"
    ctx.fire_trigger("hit", n=2)
    assert [(e["id"], e["extension"], e["values"]) for e in heard] == [
        ("demo.hit", "demo", {"n": 1, "id": "a"}), ("demo.hit", "demo", {"n": 2})]
    trigger = _reg.connections_view()["triggers"][0]
    assert trigger["count"] == 2 and trigger["last"] == {"at": heard[1]["at"], "values": {"n": 2}}
    failures = [kw for level, event, kw in log.lines if event == "trigger_listener_failed"]
    assert len(failures) == 2 and "listener boom" in failures[0]["error"]

    stop()
    stop()
    ctx.fire_trigger("hit", n=3)
    assert len(heard) == 2


def test_firing_wrongly_is_the_callers_error(tmp_path):
    reg, ctx = _load(tmp_path, lambda c: c.add_trigger("hit", "Hit", params=[{"id": "n", "type": "number"}]))
    for bad in (lambda: ctx.fire_trigger("miss"), lambda: ctx.fire_trigger("hit", n="1"),
                lambda: ctx.fire_trigger("hit", other=1)):
        with pytest.raises(ext.ExtensionError):
            bad()
    assert reg.connections_view()["triggers"][0]["count"] == 0


# ---------------------------------------------------------------------------
# A broken or slow status harms nothing else
# ---------------------------------------------------------------------------

def test_broken_statuses_show_as_problems(tmp_path):
    class Nasty(dict):
        def get(self, *_a):
            raise RuntimeError("nasty get")

    def exits():
        raise SystemExit("bye")

    def register(ctx):
        ctx.add_connection("a", "A", status=exits)
        ctx.add_connection("b", "B", status=lambda: "fine")
        ctx.add_connection("c", "C", status=lambda: Nasty())
        ctx.add_connection("d", "D", status=lambda: "connected")

    reg, _ctx = _load(tmp_path, register)
    cards = reg.connections_view()["connections"]
    assert [c["state"] for c in cards] == ["error", "error", "error", "connected"]
    assert "SystemExit: bye" in cards[0]["detail"] and "nasty get" in cards[2]["detail"]


def test_a_silent_status_is_left_alone_for_longer_each_time(tmp_path, monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(ext.time, "monotonic", lambda: clock["now"])
    asked = []

    def call_all(fns, _timeout):
        asked.append(len(fns))
        return [("timeout", None) if fn is slow else ("ok", fn()) for fn in fns]

    def slow():
        raise AssertionError("not called here")

    def register(ctx):
        ctx.add_connection("box", "Box", status=slow)
        ctx.add_connection("ok", "Fine", status=lambda: "connected")

    reg, _ctx = _load(tmp_path, register, call_all=call_all)
    gaps = []
    last = clock["now"]
    for _ in range(1000):
        before = len(asked)
        assert _card(reg)["detail"] == "Didn't answer within 1 s" and _card(reg, "demo.ok")["state"] == "connected"
        if 2 in asked[before:]:
            gaps.append(clock["now"] - last)
            last = clock["now"]
        clock["now"] += 1
    assert gaps == [0, 10, 20, 40, 80, 160, 300, 300]


def test_a_short_answer_from_call_all_is_no_answer(tmp_path):
    reg, _ctx = _load(tmp_path, lambda c: c.add_connection("box", "Box", status=lambda: "connected"),
                      call_all=lambda fns, timeout: [])
    assert _card(reg)["state"] == "error"


# ---------------------------------------------------------------------------
# Pairing
# ---------------------------------------------------------------------------

def test_pairing(tmp_path):
    answer = {"value": (True, "Paired with Bridge")}
    inside = []

    def pair():
        inside.append(reg.pair_connection("demo.box"))      # pressed again meanwhile
        if isinstance(answer["value"], Exception):
            raise answer["value"]
        return answer["value"]

    def register(ctx):
        ctx.add_connection("box", "Box", pair=pair)
        ctx.add_connection("bare", "Bare")

    reg, _ctx = _load(tmp_path, register)
    assert _card(reg)["can_pair"] is True
    assert reg.pair_connection("demo.box") == (200, {"success": True, "message": "Paired with Bridge"})
    assert inside[0][0] == 409
    answer["value"] = (False, "Press the button first")
    assert reg.pair_connection("demo.box") == (200, {"success": False, "error": "Press the button first"})
    answer["value"] = RuntimeError("boom")
    assert "boom" in reg.pair_connection("demo.box")[1]["error"]
    for other in ("demo.bare", "demo.nope", "midi"):
        assert reg.pair_connection(other)[0] == 404


def test_pairing_that_hangs(tmp_path):
    reg, _ctx = _load(tmp_path, lambda c: c.add_connection("box", "Box", pair=lambda: (True, "")),
                      call_all=lambda fns, timeout: [("timeout", None)])
    assert reg.pair_connection("demo.box")[1] == {"success": False, "error": "Didn't finish within 30 s"}


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------

def test_a_secret_setting_never_comes_back(tmp_path):
    def register(ctx):
        ctx.add_setting("host", label="Host", default="")
        ctx.add_setting("password", label="Password", type="secret")

    reg, ctx = _load(tmp_path, register)
    assert ctx.settings()["password"] is None and reg.secrets_set("demo") == []
    values, errors = reg.update_settings("demo", {"password": "hunter2-hunter2", "host": "a"})
    assert errors == [] and values == {"host": "a", "password": None}
    assert ctx.settings()["password"] == "hunter2-hunter2"
    assert reg.settings("demo")[1] == {"host": "a", "password": None}
    assert reg.secrets_set("demo") == ["password"]
    # Left out, it stays; an empty text clears it; a refused save says nothing of it.
    reg.update_settings("demo", {"host": "b"})
    assert ctx.settings()["password"] == "hunter2-hunter2"
    values, errors = reg.update_settings("demo", {"host": 3})
    assert errors and "hunter2" not in json.dumps([values, errors])
    reg.update_settings("demo", {"password": ""})
    assert reg.secrets_set("demo") == [] and not ctx.settings()["password"]
    path = ext.settings_path(tmp_path / "extensions", "demo")
    assert path.stat().st_mode & 0o077 == 0


def test_secrets_are_struck_from_everything_shown(tmp_path):
    held = {}

    def broken_status():
        raise RuntimeError(f"refused {held['ctx'].settings()['password']}")

    def register(ctx):
        held["ctx"] = ctx
        ctx.add_setting("password", label="Password", type="secret")
        held["box"] = ctx.add_connection("box", "Box", status=broken_status,
                                         pair=lambda: (False, "no: " + ctx.settings()["password"]))
        ctx.add_trigger("hit", "Hit", params=[{"id": "line"}])

    reg, ctx = _load(tmp_path, register)
    reg.update_settings("demo", {"password": "old s3cret/word"})
    held["box"].sent("auth old s3cret/word", note="old s3cret/word")
    held["box"].received("x" * 190 + " old s3cret/word")        # cut in the middle of it when shown
    held["box"].sent("GET /?p=old%20s3cret%2Fword")             # as it goes in a URL
    ctx.fire_trigger("hit", line="pw old s3cret/word")
    for new in (None, "new s3cret/word"):
        if new:                                                  # the old one is still in the messages
            reg.update_settings("demo", {"password": new})
        shown = json.dumps([reg.connections_view(), reg.pair_connection("demo.box")])
        assert "s3cret" not in shown and "old s" not in shown and "auth" in shown
