"""Extension hooks for shows: paths, snapshots, restore, pre-show lines,
the clock, and Socket.IO handlers (extensions.py, docs/EXTENSIONS.md), and
the pure helpers behind the routes and events they rely on.

Entry points are faked, as in test_extensions.py.
"""
import math
from pathlib import Path

import beat_clock
import effects
import extensions as ext
import flash_layer
import preshow
import pytest
import show_snapshot
import show_state
from flask import Flask


class FakeEP:
    def __init__(self, name, obj):
        self.name, self._obj, self.dist = name, obj, None

    def load(self):
        return self._obj


class Log:
    def __init__(self):
        self.lines = []

    def error(self, event, **kw):
        self.lines.append(("error", event, kw))

    def warning(self, event, **kw):
        self.lines.append(("warning", event, kw))

    def info(self, event, **kw):
        self.lines.append(("info", event, kw))


def _load(tmp_path, register, **core_kw):
    core = ext.Core(data_dir=tmp_path / "extensions", **core_kw)
    reg = ext.load_all(Flask("test"), core, {}, entry_points=[FakeEP("demo", register)])
    return reg, reg.get("demo")


def _paths(tmp_path):
    return {"data_root": tmp_path, "snapshot_dir": tmp_path / "snapshots", "audio_dir": tmp_path / "audio",
            "chat_db": tmp_path / "chat.db", "user_fixtures_dir": tmp_path / "fixtures"}


# ---------------------------------------------------------------------------
# ctx.paths, ctx.snapshot_bytes, ctx.snapshot, ctx.clock_status
# ---------------------------------------------------------------------------

def test_paths_are_read_when_asked(tmp_path):
    where = _paths(tmp_path)
    seen = {}
    _reg, rec = _load(tmp_path, lambda ctx: seen.setdefault("ctx", ctx), paths=lambda: where)
    ctx = seen["ctx"]
    assert rec.status == "loaded"
    assert ctx.paths.snapshot_dir == tmp_path / "snapshots"
    assert isinstance(ctx.paths.chat_db, Path)
    where["user_fixtures_dir"] = tmp_path / "moved"
    assert ctx.paths.user_fixtures_dir == tmp_path / "moved"


def test_snapshot_bytes_reads_only_snapshot_files(tmp_path):
    seen = {}
    _load(tmp_path, lambda ctx: seen.setdefault("ctx", ctx), paths=lambda: _paths(tmp_path))
    ctx = seen["ctx"]
    (tmp_path / "snapshots").mkdir()
    good = "20261210-201500-opening-night.zip"
    (tmp_path / "snapshots" / good).write_bytes(b"PK zip")
    assert ctx.snapshot_bytes(good) == b"PK zip"
    with pytest.raises(FileNotFoundError):
        ctx.snapshot_bytes("20261210-201501-gone.zip")
    for bad in ("../chat.db", "notes.txt", "", None):
        with pytest.raises(ext.ExtensionError):
            ctx.snapshot_bytes(bad)


def test_snapshot_validates_and_passes_keep(tmp_path):
    calls = []
    seen = {}

    def snap(name, note, keep):
        calls.append((name, note, keep))
        return b"zip"

    _load(tmp_path, lambda ctx: seen.setdefault("ctx", ctx), snapshot=snap)
    ctx = seen["ctx"]
    assert ctx.snapshot("  Nightly   backup ", "before\nthe show") == b"zip"
    assert ctx.snapshot("Keep me", keep=True) == b"zip"
    assert calls == [("Nightly backup", "before\nthe show", False), ("Keep me", "", True)]
    with pytest.raises(ext.ExtensionError):
        ctx.snapshot("")
    with pytest.raises(ext.ExtensionError):
        ctx.snapshot("x" * (show_snapshot.MAX_NAME + 1))


def test_hooks_missing_from_the_core_raise_extension_error(tmp_path):
    seen = {}
    _load(tmp_path, lambda ctx: seen.setdefault("ctx", ctx))
    ctx = seen["ctx"]
    for call in (lambda: ctx.paths, lambda: ctx.snapshot("x"), ctx.clock_status):
        with pytest.raises(ext.ExtensionError):
            call()


def test_clock_status_comes_from_the_core(tmp_path):
    seen = {}
    verdict = {"status": "ok", "detail": "Synchronised", "info": {"ntp_synchronized": True}}
    _load(tmp_path, lambda ctx: seen.setdefault("ctx", ctx), clock_status=lambda: verdict)
    assert seen["ctx"].clock_status() == verdict


class _Sink:
    def message(self, data, t):
        pass

    def reset(self):
        pass


def test_midi_timecode_reaches_the_core(tmp_path):
    seen, calls = {}, []
    _load(tmp_path, lambda ctx: seen.setdefault("ctx", ctx), midi_timecode=lambda port, sink: calls.append((port, sink)))
    sink = _Sink()
    seen["ctx"].listen_midi_timecode("QLab", sink)
    seen["ctx"].listen_midi_timecode("QLab", None)       # no sink: no port either
    assert calls == [("QLab", sink), (None, None)]
    with pytest.raises(ext.ExtensionError):
        seen["ctx"].listen_midi_timecode("QLab", object())


def test_midi_timecode_missing_on_this_server(tmp_path):
    seen = {}
    _load(tmp_path, lambda ctx: seen.setdefault("ctx", ctx))
    with pytest.raises(ext.ExtensionError):
        seen["ctx"].listen_midi_timecode("QLab", _Sink())


# ---------------------------------------------------------------------------
# ctx.on_restore
# ---------------------------------------------------------------------------

def test_restore_hooks_run_in_order_and_failures_stay_contained(tmp_path):
    calls = []
    log = Log()

    def register(ctx):
        def first(members, manifest):
            calls.append(("first", sorted(members), manifest["name"]))
            manifest["name"] = "changed"            # its own copy
            with pytest.raises(TypeError):
                members["workspace.qxw"] = b""      # read-only

        def broken(members, manifest):
            raise RuntimeError("disk full")

        def last(members, manifest):
            calls.append(("last", manifest["name"]))
        ctx.on_restore(first)
        ctx.on_restore(broken)
        ctx.on_restore(last)

    reg, rec = _load(tmp_path, register, log=log)
    assert ext.ExtensionRecord.to_json(rec)["restore_hooks"] == 3
    files = {"workspace.qxw": b"<x/>", "palettes.json": b"{}"}
    results = reg.run_restore_hooks(files, {"name": "Opening"})
    assert calls == [("first", ["palettes.json", "workspace.qxw"], "Opening"), ("last", "Opening")]
    assert [r["ok"] for r in results] == [True, False, True]
    assert results[1]["error"] == "RuntimeError: disk full"
    assert any(e == "extension_restore_hook_failed" for _lvl, e, _kw in log.lines)


class _OwnTimeout(BaseException):
    """Stands in for an eventlet.Timeout an extension started itself."""


@pytest.mark.parametrize("raised", [SystemExit(3), _OwnTimeout("slow"), GeneratorExit()])
def test_restore_hooks_contain_base_exceptions(tmp_path, raised):
    """A restore must reach the QLC+ restart: SystemExit or an extension's
    own eventlet.Timeout in a hook is that hook's failure, not the restore's."""
    calls = []

    def register(ctx):
        def broken(members, manifest):
            raise raised
        ctx.on_restore(broken)
        ctx.on_restore(lambda members, manifest: calls.append("after"))

    reg, _rec = _load(tmp_path, register, log=Log())
    results = reg.run_restore_hooks({}, {})
    assert [r["ok"] for r in results] == [False, True] and calls == ["after"]


@pytest.mark.parametrize("raised", [KeyboardInterrupt(), ext._GreenletExit()])
def test_stopping_the_process_or_request_still_propagates(tmp_path, raised):
    def register(ctx):
        def stop(members, manifest):
            raise raised
        ctx.on_restore(stop)
        ctx.add_preshow_check(lambda: (_ for _ in ()).throw(raised))
        ctx.add_flag("f", lambda: (_ for _ in ()).throw(raised))

    reg, _rec = _load(tmp_path, register)
    with pytest.raises(type(raised)):
        reg.run_restore_hooks({}, {})
    with pytest.raises(type(raised)):
        reg.preshow_lines()
    with pytest.raises(type(raised)):
        reg.flags()


def test_flags_accent_and_socket_handlers_contain_system_exit(tmp_path):
    registered = {}

    def bail(*_a):
        raise SystemExit(1)

    def register(ctx):
        ctx.add_flag("f", bail)
        ctx.add_accent(bail)
        ctx.add_socket_handler("go", bail)

    reg, _rec = _load(tmp_path, register, log=Log(),
                      socket_on=lambda event, fn: registered.__setitem__(event, fn))
    assert reg.flags() == {"demo.f": False}
    assert reg.accent(lambda c: c) is None
    answer = next(iter(registered.values()))({})
    assert answer["success"] is False


def test_on_restore_needs_a_function(tmp_path):
    _reg, rec = _load(tmp_path, lambda ctx: ctx.on_restore("nope"))
    assert rec.status == "failed"


# ---------------------------------------------------------------------------
# ctx.add_preshow_check
# ---------------------------------------------------------------------------

def test_preshow_lines_are_warnings_at_most(tmp_path):
    def register(ctx):
        ctx.add_preshow_check(lambda: ("ok", "Backup is 2 h old"), label="Backup")
        ctx.add_preshow_check(lambda: ("fail", "No backup  for\n3 days"), label="Backup age")
        ctx.add_preshow_check(lambda: {"status": "skip", "message": "Off"})
        ctx.add_preshow_check(lambda: 1 / 0)
        ctx.add_preshow_check(lambda: "nonsense")

    reg, rec = _load(tmp_path, register)
    lines = reg.preshow_lines()
    assert [(line["id"], line["status"]) for line in lines] == [
        ("ext-demo-1", "ok"), ("ext-demo-2", "warn"), ("ext-demo-3", "skip"),
        ("ext-demo-4", "warn"), ("ext-demo-5", "warn")]
    assert lines[1]["detail"] == "No backup for 3 days" and lines[1]["label"] == "Backup age"
    assert lines[2]["label"] == "demo"
    assert "ZeroDivisionError" in lines[3]["detail"]
    assert ext.ExtensionRecord.to_json(rec)["preshow_checks"] == [line["id"] for line in lines]


def test_preshow_checks_that_dont_answer_in_time(tmp_path):
    """The core runs the checks side by side with a time limit (call_all);
    one that didn't answer is a warning saying so."""
    seen = {}

    def call_all(fns, timeout):
        seen["timeout"] = timeout
        return [("ok", fns[0]()), ("timeout", None), ("error", SystemExit(2))]

    def register(ctx):
        ctx.add_preshow_check(lambda: ("ok", "Fine"), label="Quick")
        ctx.add_preshow_check(lambda: ("ok", "never asked"), label="Slow")
        ctx.add_preshow_check(lambda: ("ok", "never asked"), label="Exits")

    reg, _rec = _load(tmp_path, register, call_all=call_all)
    lines = reg.preshow_lines()
    assert seen["timeout"] == ext.PRESHOW_CHECK_TIMEOUT_S == 1.0
    assert [(line["status"], line["detail"]) for line in lines] == [
        ("ok", "Fine"), ("warn", "Didn't answer within 1 s"), ("warn", "The check failed: SystemExit: 2")]


def test_preshow_checks_short_answer_counts_as_no_answer(tmp_path):
    def register(ctx):
        ctx.add_preshow_check(lambda: ("ok", "a"))
        ctx.add_preshow_check(lambda: ("ok", "b"))

    reg, _rec = _load(tmp_path, register, call_all=lambda fns, timeout: [("ok", ("ok", "a"))])
    assert [line["status"] for line in reg.preshow_lines()] == ["ok", "warn"]


def test_preshow_checks_without_a_core_runner_still_contain_system_exit(tmp_path):
    def register(ctx):
        ctx.add_preshow_check(lambda: (_ for _ in ()).throw(SystemExit(1)))

    reg, _rec = _load(tmp_path, register)
    assert reg.preshow_lines()[0]["status"] == "warn"


def test_preshow_evaluate_never_fails_on_an_extension_line():
    facts = {"health": {"dmx_device": "usb", "qlc_ws": True, "qlc_bridge_ok": True, "workspace_loaded": True,
                        "last_dmx_write_age_s": 1.0},
             "fixtures": [], "extensions": [{"id": "ext-demo-1", "label": "Backup", "status": "fail",
                                             "detail": "old", "extension": "demo"}]}
    report = preshow.evaluate(facts)
    line = next(c for c in report["checks"] if c["id"] == "ext-demo-1")
    assert line["status"] == "warn" and line["extension"] == "demo"
    assert "Backup: old" in report["problems"]


# ---------------------------------------------------------------------------
# ctx.add_socket_handler
# ---------------------------------------------------------------------------

def test_socket_handlers_are_registered_namespaced(tmp_path):
    registered = {}
    log = Log()

    def register(ctx):
        assert ctx.add_socket_handler("ping", lambda data: {"pong": data}) == "ext.demo.ping"
        ctx.add_socket_handler("boom", lambda data: 1 / 0)

    _reg, rec = _load(tmp_path, register, log=log, socket_on=lambda event, fn: registered.__setitem__(event, fn))
    assert rec.status == "loaded"
    assert sorted(registered) == ["ext.demo.boom", "ext.demo.ping"]
    assert registered["ext.demo.ping"]({"t": 1}) == {"pong": {"t": 1}}
    assert registered["ext.demo.ping"]() == {"pong": None}
    answer = registered["ext.demo.boom"]({})
    assert answer["success"] is False and "ZeroDivisionError" in answer["error"]
    assert any(e == "extension_socket_failed" for _lvl, e, _kw in log.lines)
    rec.context._close_events()
    assert registered["ext.demo.ping"]({})["success"] is False


def test_socket_handlers_without_core_support_fail_the_extension(tmp_path):
    _reg, rec = _load(tmp_path, lambda ctx: ctx.add_socket_handler("ping", lambda d: d))
    assert rec.status == "failed" and "Socket.IO" in rec.error


@pytest.mark.parametrize("declare", [
    lambda ctx: ctx.add_socket_handler("Bad Name", lambda d: d),
    lambda ctx: ctx.add_socket_handler("ping", "nope"),
    lambda ctx: (ctx.add_socket_handler("ping", lambda d: d), ctx.add_socket_handler("ping", lambda d: d)),
    lambda ctx: ctx.add_preshow_check("nope"),
])
def test_invalid_hook_declarations_fail_the_extension(tmp_path, declare):
    _reg, rec = _load(tmp_path, declare, socket_on=lambda e, f: None)
    assert rec.status == "failed"


def test_api_version_is_unchanged_by_additions():
    assert ext.API_VERSION == 1


# ---------------------------------------------------------------------------
# Pure helpers behind the routes and events
# ---------------------------------------------------------------------------

def test_flash_owner_count():
    holds = [{"owner": "sio:a"}, {"owner": "sio:a"}, {"owner": "api"}, {"owner": "sio:b"}]
    assert flash_layer.owner_count(holds) == 3
    assert flash_layer.owner_count([]) == 0 and flash_layer.owner_count(None) == 0


@pytest.mark.parametrize("body,expected", [
    ({"bpm": 128}, (128.0, None)),
    ({"bpm": 99.999}, (100.0, None)),
    ({"bpm": 120, "phase": 0}, (120.0, 0.0)),
    ({"bpm": 120, "phase": 0.75}, (120.0, 0.75)),
])
def test_parse_tempo(body, expected):
    bpm, phase, err = effects.parse_tempo(body)
    assert err is None and (bpm, phase) == expected


@pytest.mark.parametrize("body", [
    None, [], {}, {"bpm": "120"}, {"bpm": True}, {"bpm": 5}, {"bpm": 301}, {"bpm": math.nan},
    {"bpm": 120, "phase": 1}, {"bpm": 120, "phase": -0.1}, {"bpm": 120, "phase": "0"},
])
def test_parse_tempo_refuses(body):
    bpm, phase, err = effects.parse_tempo(body)
    assert bpm is None and err


def test_set_tempo_keeps_the_phase():
    clock = beat_clock.BeatClock(min_bpm=10, max_bpm=300)
    clock.set_tempo(120, 100.0)                       # starts the clock: a beat at 100.0
    snap = clock.snapshot()
    assert beat_clock.position_at(snap, 100.0) == pytest.approx(0.0)
    assert beat_clock.last_beat_at(snap, 101.2) == pytest.approx(101.0)
    clock.set_tempo(60, 101.25)                       # half a beat in at the old tempo
    snap = clock.snapshot()
    assert beat_clock.position_at(snap, 101.25) == pytest.approx(2.5)
    assert beat_clock.position_at(snap, 101.75) == pytest.approx(3.0)
    assert beat_clock.last_beat_at(snap, 102.0) == pytest.approx(101.75)


def test_last_beat_needs_a_tempo():
    assert beat_clock.last_beat_at(None, 5.0) is None
    clock = beat_clock.BeatClock()
    clock.set_tempo(0, 1.0)
    assert clock.snapshot() is None


def test_show_running():
    idle = {"active": False, "stack": None, "current": None}
    assert show_state.running(idle, []) == {"running": False, "cue_stack": None, "cue_lists": []}
    loaded = {"active": True, "stack": {"id": 2, "name": "Act 1"}, "current": None}
    assert show_state.running(loaded, [])["running"] is False
    on_cue = {"active": True, "stack": {"id": 2, "name": "Act 1"}, "current": {"id": "c3", "number_text": "3"}}
    assert show_state.running(on_cue, []) == {
        "running": True, "cue_stack": {"id": 2, "name": "Act 1", "cue": "3"}, "cue_lists": []}
    assert show_state.running(None, {5, 1}) == {"running": True, "cue_stack": None, "cue_lists": [1, 5]}


def test_member_for_path(tmp_path):
    paths = {"workspace.qxw": tmp_path / "default.qxw", "palettes.json": tmp_path / "palettes.json",
             "fixture_groups.json": tmp_path / "fixture_groups.studio.json"}
    assert show_snapshot.member_for_path(tmp_path / "default.qxw", paths) == "workspace.qxw"
    assert show_snapshot.member_for_path(str(tmp_path / "palettes.json"), paths) == "palettes.json"
    assert show_snapshot.member_for_path(tmp_path / "fixture_groups.studio.json", paths) == "fixture_groups.json"
    assert show_snapshot.member_for_path(tmp_path / "show_state.json", paths) is None
    assert show_snapshot.member_for_path(tmp_path / "stage_background.png", paths, tmp_path) == "stage_background"
    assert show_snapshot.member_for_path(tmp_path / "other" / "stage_background.png", paths, tmp_path) is None


def test_a_restore_hook_that_hangs_is_given_up_on_and_the_rest_still_run(tmp_path):
    """A hook stuck for ever mustn't keep QLC+ from restarting on the restored
    show: each hook gets Core.call_all with the restore timeout."""
    seen = []

    def call_all(fns, timeout):
        seen.append(timeout)
        if len(seen) == 1:
            return [("timeout", None)]       # what call_all says for a hook that didn't answer
        return [("ok", fn()) for fn in fns]

    calls = []

    def register(ctx):
        ctx.on_restore(lambda members, manifest: calls.append("stuck"))
        ctx.on_restore(lambda members, manifest: calls.append(manifest["name"]))

    log = Log()
    reg, _rec = _load(tmp_path, register, call_all=call_all, log=log)
    results = reg.run_restore_hooks({}, {"name": "Opening"}, timeout=2.5)
    assert seen == [2.5, 2.5]
    assert [r["ok"] for r in results] == [False, True] and calls == ["Opening"]
    assert results[0]["error"] == "Didn't finish within 2.5 s"
    assert any(e == "extension_restore_hook_failed" for _lvl, e, _kw in log.lines)


# ---------------------------------------------------------------------------
# ctx.add_clock_source
# ---------------------------------------------------------------------------

def test_a_clock_source_is_listed_with_the_registry(tmp_path):
    ids = []

    def register(ctx):
        ids.append(ctx.add_clock_source("link", " My  decks ", snapshot=lambda: {"bpm": 120, "beat_at": 1.0}))

    reg, rec = _load(tmp_path, register)
    assert ids == ["demo.link"] and rec.to_json()["clock_sources"] == ["demo.link"]
    [source] = reg.clock_sources()
    assert (source.id, source.label, source.extension) == ("demo.link", "My decks", "demo")
    assert source.snapshot()["bpm"] == 120


@pytest.mark.parametrize("args,kw", [
    (("Bad id", "X"), {"snapshot": dict}), (("link", ""), {"snapshot": dict}), (("link", "X"), {"snapshot": None})])
def test_a_clock_source_that_cannot_work_is_refused(tmp_path, args, kw):
    reg, _rec = _load(tmp_path, lambda ctx: ctx.add_clock_source(*args, **kw))
    assert reg.clock_sources() == []


def test_a_clock_source_declared_twice_is_refused(tmp_path):
    def register(ctx):
        for _ in range(2):
            ctx.add_clock_source("link", "Decks", snapshot=dict)
    assert _load(tmp_path, register)[0].clock_sources() == []


# ---------------------------------------------------------------------------
# ctx.add_audio_effect, ctx.audio_snapshot
# ---------------------------------------------------------------------------

def _effect_parse(options):
    if "mode" in options and options["mode"] not in ("a", "b"):
        return None, "mode must be a or b"
    return {"mode": options.get("mode", "a")}, None


def test_an_audio_effect_is_listed_and_parses_its_options(tmp_path):
    ids = []

    def register(ctx):
        ids.append(ctx.add_audio_effect("layers", " Layers ", start=lambda o, rig: o,
                                        frame=lambda s, a, t: [], parse=_effect_parse, hint="Per group"))

    reg, rec = _load(tmp_path, register)
    assert ids == ["demo.layers"] and rec.to_json()["audio_effects"] == ["demo.layers"]
    [effect] = reg.audio_effects()
    assert effect.to_json() == {"id": "demo.layers", "extension": "demo", "label": "Layers", "hint": "Per group"}
    assert effect.parse_options(None) == ({"mode": "a"}, None)
    assert effect.parse_options({"mode": "b"}) == ({"mode": "b"}, None)
    assert effect.parse_options({"mode": "c"}) == (None, "mode must be a or b")
    assert effect.parse_options([1])[1] == "options must be an object"


def test_an_audio_effect_whose_parse_raises_or_returns_junk_refuses_the_options():
    boom = ext.AudioEffect("d.x", "d", "X", "", start=dict, frame=dict, parse=lambda o: 1 / 0)
    assert "X:" in boom.parse_options({})[1]
    junk = ext.AudioEffect("d.x", "d", "X", "", start=dict, frame=dict, parse=lambda o: "nope")
    assert junk.parse_options({})[1]
    plain = ext.AudioEffect("d.x", "d", "X", "", start=dict, frame=dict)
    assert plain.parse_options({"k": 1}) == ({"k": 1}, None)


@pytest.mark.parametrize("args,kw", [
    (("Bad id", "X"), {"start": dict, "frame": dict}), (("fx", ""), {"start": dict, "frame": dict}),
    (("fx", "X"), {"start": None, "frame": dict}), (("fx", "X"), {"start": dict, "frame": None}),
    (("fx", "X"), {"start": dict, "frame": dict, "parse": "no"})])
def test_an_audio_effect_that_cannot_work_is_refused(tmp_path, args, kw):
    reg, _rec = _load(tmp_path, lambda ctx: ctx.add_audio_effect(*args, **kw))
    assert reg.audio_effects() == []


def test_audio_snapshot_reads_the_core(tmp_path):
    seen = {}
    _load(tmp_path, lambda ctx: seen.setdefault("ctx", ctx), audio=lambda: {"level": 0.5})
    assert seen["ctx"].audio_snapshot() == {"level": 0.5}
    seen.clear()
    _load(tmp_path, lambda ctx: seen.setdefault("ctx", ctx))
    with pytest.raises(ext.ExtensionError, match="audio readings"):
        seen["ctx"].audio_snapshot()
