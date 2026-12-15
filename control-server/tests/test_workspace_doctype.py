"""Every workspace the server writes carries <!DOCTYPE Workspace> (#434).

QLC+ 4.14 loads a workspace only if its DTD is named Workspace;
ElementTree drops the line, so before this every save left a file QLC+
ignored at its next start."""
import xml.etree.ElementTree as ET

import pytest
import workspace_file as wf

NS = wf.WORKSPACE_NS
BARE = (f'<?xml version=\'1.0\' encoding=\'UTF-8\'?>\n<Workspace xmlns="{NS}" CurrentWindow="VirtualConsole">'
        f'<Engine><Function ID="1" Type="Scene" Name="On"/></Engine></Workspace>').encode()


def _head(data: bytes) -> list:
    return data.splitlines()[:2]


# ── workspace_file ──

def test_adds_the_doctype_after_the_declaration():
    out = wf.with_doctype(BARE)
    assert _head(out) == [b"<?xml version='1.0' encoding='UTF-8'?>", b"<!DOCTYPE Workspace>"]
    assert ET.fromstring(out).tag == f"{{{NS}}}Workspace"
    assert out.endswith(BARE.split(b"\n", 1)[1])


def test_adds_a_declaration_when_there_is_none():
    body = BARE.split(b"\n", 1)[1]
    out = wf.with_doctype(body)
    assert _head(out) == [wf.DECLARATION.encode(), b"<!DOCTYPE Workspace>"]


def test_keeps_a_byte_order_mark_first():
    out = wf.with_doctype(b"\xef\xbb\xbf" + BARE)
    assert out.startswith(b"\xef\xbb\xbf<?xml") and b"<!DOCTYPE Workspace>" in out


def test_leaves_files_that_have_one_or_are_not_workspaces():
    good = wf.with_doctype(BARE)
    assert wf.with_doctype(good) == good
    fixture = b'<?xml version="1.0"?>\n<FixtureDefinition xmlns="x"/>'
    assert wf.with_doctype(fixture) == fixture
    commented = b'<?xml version="1.0"?><!-- <Workspace> --><Other/>'
    assert wf.with_doctype(commented) == commented
    assert wf.with_doctype(b"") == b""


def test_serialize_writes_declaration_doctype_and_no_prefix():
    out = wf.serialize(ET.fromstring(BARE))
    assert _head(out) == [wf.DECLARATION.encode(), b"<!DOCTYPE Workspace>"]
    assert b"ns0:" not in out and out.endswith(b"\n")


# ── the server's write paths ──

@pytest.fixture
def ws(tmp_path, monkeypatch):
    import app as app_module
    path = tmp_path / "default.qxw"
    path.write_bytes(BARE)
    monkeypatch.setattr(app_module, "WORKSPACE_PATH", path)
    monkeypatch.setattr(app_module, "WORKSPACE_DIR", tmp_path)
    monkeypatch.setattr(app_module, "_show_changed", lambda *a, **k: None)
    monkeypatch.setattr(app_module, "_note_show_write", lambda *a, **k: None)
    return app_module, path


def test_atomic_write_tree_keeps_the_doctype(ws):
    app_module, path = ws
    tree = ET.parse(path)
    app_module._atomic_write_tree(tree)
    data = path.read_bytes()
    assert b"<!DOCTYPE Workspace>" in data[:200]
    assert ET.fromstring(data).find(f"{{{NS}}}Engine/{{{NS}}}Function").get("Name") == "On"


def test_strip_to_fixtures_keeps_the_doctype(ws):
    app_module, path = ws
    app_module._strip_workspace_to_fixtures(path)
    assert wf.has_doctype(path.read_bytes())


def test_write_file_atomic_adds_it_to_workspaces_only(ws, tmp_path):
    app_module, path = ws
    app_module._write_file_atomic(path, BARE)
    assert wf.has_doctype(path.read_bytes())
    other = tmp_path / "groups.json"
    app_module._write_file_atomic(other, b'{"a": 1}')
    assert other.read_bytes() == b'{"a": 1}'


def test_atomic_copy_to_a_workspace_adds_it(ws, tmp_path):
    app_module, path = ws
    src = tmp_path / "named.qxw"
    src.write_bytes(BARE)
    app_module._atomic_copy(src, path)
    assert wf.has_doctype(path.read_bytes())
    plain = tmp_path / "x.txt"
    plain.write_bytes(b"hello")
    app_module._atomic_copy(plain, tmp_path / "y.txt")
    assert (tmp_path / "y.txt").read_bytes() == b"hello"


def test_startup_fixes_files_that_lost_it(ws, tmp_path):
    app_module, path = ws
    (tmp_path / "autostart.qxw").write_bytes(BARE)
    (tmp_path / "studio.qxw").write_bytes(wf.with_doctype(BARE))
    fixed = app_module._add_missing_workspace_doctypes()
    assert sorted(fixed) == ["autostart.qxw", "default.qxw"]
    for name in ("default.qxw", "autostart.qxw", "studio.qxw"):
        assert wf.has_doctype((tmp_path / name).read_bytes())
    assert app_module._add_missing_workspace_doctypes() == []


def test_import_adds_it(ws):
    pytest.importorskip("flask")
    import io
    app_module, path = ws
    app_module.app.config["TESTING"] = True
    client = app_module.app.test_client()
    resp = client.post("/api/workspaces/import",
                       data={"workspace": (io.BytesIO(BARE), "gig.qxw")},
                       content_type="multipart/form-data")
    if resp.status_code == 503:
        pytest.skip("workspace import needs a local host")
    assert resp.status_code == 201, resp.get_data(as_text=True)
    assert wf.has_doctype((path.parent / "gig.qxw").read_bytes())


def test_snapshot_restore_writes_it_even_when_the_snapshot_lacked_it():
    import show_snapshot as ss
    restored = (f'<?xml version="1.0" encoding="UTF-8"?>\n<Workspace xmlns="{NS}"><Engine>'
                f'<InputOutputMap><Universe Name="U" ID="0"/></InputOutputMap></Engine></Workspace>').encode()
    local = (f'<?xml version="1.0" encoding="UTF-8"?>\n<Workspace xmlns="{NS}"><Engine>'
             f'<InputOutputMap><Universe Name="U" ID="0"><Output Plugin="DMX USB" Line="0"/></Universe>'
             f'</InputOutputMap></Engine></Workspace>').encode()
    out, kept = ss.keep_output_patch(restored, local)
    assert kept and wf.has_doctype(out)


# ── #420: after a /loadProject reload the simple desk is reset ──

def test_a_reload_resets_every_simple_desk_universe(ws, monkeypatch):
    app_module, path = ws
    sent = []

    async def reply(command, marker, timeout=2.0):
        sent.append((command, marker))
        return "QLC+API|getChannelsValues|1|0|#000000"

    monkeypatch.setattr(app_module, "MOCK_DMX", False)
    monkeypatch.setattr(app_module, "_qlc_request_reply", reply)

    def run(coro, timeout=10):
        import asyncio
        return asyncio.run(coro)

    monkeypatch.setattr(app_module, "_qlc_run", run)
    # The studio workspace patches one universe: resetting one QLC+ doesn't
    # have wedges it, so only universe 1 is reset.
    path.write_bytes(wf.with_doctype(
        f'<Workspace xmlns="{NS}"><Engine><InputOutputMap><Universe Name="U1" ID="0">'
        f'<Output Plugin="DMX USB" Line="0"/></Universe></InputOutputMap></Engine></Workspace>'.encode()))
    app_module._reset_simple_desk_after_load()
    assert sent == [("QLC+API|sdResetUniverse|1", "getChannelsValues")]

    sent.clear()
    path.write_bytes(wf.with_doctype(
        f'<Workspace xmlns="{NS}"><Engine><InputOutputMap><Universe ID="0"/><Universe ID="2"/>'
        f'</InputOutputMap></Engine></Workspace>'.encode()))
    app_module._reset_simple_desk_after_load()
    assert [c for c, _ in sent] == ["QLC+API|sdResetUniverse|1", "QLC+API|sdResetUniverse|3"]

    sent.clear()
    path.write_bytes(BARE)                      # no InputOutputMap: nothing to reset
    app_module._reset_simple_desk_after_load()
    assert sent == []


def test_restart_resets_the_desk_only_after_a_reload(ws, monkeypatch):
    app_module, path = ws
    calls = []
    monkeypatch.setattr(app_module, "_reset_simple_desk_after_load", lambda: calls.append("reset"))
    monkeypatch.setattr(app_module, "_ensure_even_master", lambda: 0)
    monkeypatch.setattr(app_module, "_gm_file_update", lambda **k: None)
    monkeypatch.setattr(app_module, "_preview_unpatch", None)

    class Host:
        def __init__(self, result):
            self.result = result

        def can(self, what):
            return True

        def restart_qlc(self):
            return self.result

        def qlc_status(self):
            return True, "running"

    monkeypatch.setattr(app_module, "HOST", Host({"success": True, "reloaded": True}))
    app_module._restart_qlc()
    monkeypatch.setattr(app_module, "HOST", Host({"success": True}))
    app_module._restart_qlc()
    assert calls == ["reset"]


# ── review follow-ups ──

def test_startup_leaves_a_workspace_with_missing_fixtures_alone(ws, tmp_path, monkeypatch):
    app_module, path = ws
    monkeypatch.setattr(app_module, "_workspace_missing_fixtures",
                        lambda data, *a: [{"manufacturer": "Acme", "model": "Beam 1"}] if b"Beam" in data else [])
    beam = BARE.replace(b"<Engine>", b"<Engine><Fixture><Model>Beam 1</Model></Fixture>")
    (tmp_path / "gig.qxw").write_bytes(beam)
    assert app_module._add_missing_workspace_doctypes() == ["default.qxw"]
    assert (tmp_path / "gig.qxw").read_bytes() == beam      # stock QLC+ would stop at a dialog


def test_fixing_the_live_workspace_asks_for_a_qlc_restart(ws, monkeypatch):
    app_module, path = ws
    updates = []

    class Host:
        opens_preview_copy = False

        def can(self, what):
            return what == "qlc_restart"

    monkeypatch.setattr(app_module, "HOST", Host())
    monkeypatch.setattr(app_module, "MOCK_DMX", False)
    monkeypatch.setattr(app_module, "_qlc_service_started_at", lambda: "stamp-1")
    monkeypatch.setattr(app_module, "_gm_file_update", lambda **k: updates.append(k))
    app_module._add_missing_workspace_doctypes()
    assert updates == [{"even_pending_qlc_start": "stamp-1"}]
    updates.clear()
    app_module._add_missing_workspace_doctypes()    # nothing left to fix
    assert updates == []


def test_preview_resets_the_universes_of_the_copy_it_loaded(ws, monkeypatch):
    app_module, path = ws
    import output_patch

    class Host:
        opens_preview_copy = True

    monkeypatch.setattr(app_module, "HOST", Host())
    expected = sorted({int(u["universe"]) + 1 for u in output_patch.read_universes(output_patch.preview_copy(BARE))})
    assert expected and app_module._simple_desk_universes() == expected


def test_a_failed_reset_doesnt_stop_the_others_and_output_is_resent(ws, monkeypatch):
    app_module, path = ws
    sent, resends = [], []
    path.write_bytes(wf.with_doctype(
        f'<Workspace xmlns="{NS}"><Engine><InputOutputMap><Universe ID="0"/><Universe ID="1"/>'
        f'</InputOutputMap></Engine></Workspace>'.encode()))

    async def reply(command, marker, timeout=2.0):
        sent.append(command)
        if command.endswith("|1"):
            raise TimeoutError
        return "QLC+API|getChannelsValues|1|0"

    def run(coro, timeout=10):
        import asyncio
        return asyncio.run(coro)

    monkeypatch.setattr(app_module, "MOCK_DMX", False)
    monkeypatch.setattr(app_module, "_qlc_request_reply", reply)
    monkeypatch.setattr(app_module, "_qlc_run", run)
    monkeypatch.setattr(app_module, "_request_output_resend", lambda: resends.append(1))
    app_module._reset_simple_desk_after_load()
    assert sent == ["QLC+API|sdResetUniverse|1", "QLC+API|sdResetUniverse|2"]
    assert resends == [1]


def test_restart_holds_the_last_look_saver_off(ws, monkeypatch):
    app_module, path = ws
    seen = []
    monkeypatch.setattr(app_module, "_reset_simple_desk_after_load",
                        lambda: seen.append(app_module._qlc_restarts_running))
    monkeypatch.setattr(app_module, "_ensure_even_master", lambda: 0)
    monkeypatch.setattr(app_module, "_gm_file_update", lambda **k: None)
    monkeypatch.setattr(app_module, "_preview_unpatch", None)

    class Host:
        def can(self, what):
            return True

        def restart_qlc(self):
            return {"success": True, "reloaded": True}

    monkeypatch.setattr(app_module, "HOST", Host())
    app_module._restart_qlc()
    assert seen == [1] and app_module._qlc_restarts_running == 0


@pytest.mark.parametrize("script", ["workspace_inject", "fixture_groups_sync"])
def test_the_cli_workspace_writers_keep_the_doctype(script, tmp_path):
    import importlib.util
    import json
    from pathlib import Path
    lib = Path(__file__).resolve().parents[2] / "scripts" / "lib"
    spec = importlib.util.spec_from_file_location(script, lib / f"{script}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    src, out = tmp_path / "in.qxw", tmp_path / "out.qxw"
    src.write_bytes(wf.with_doctype(BARE))
    if script == "workspace_inject":
        assert mod.inject_scene(str(src), '<Function Type="Scene" Name="New"/>', str(out), 9)
    else:
        groups = tmp_path / "groups.json"
        groups.write_text(json.dumps({"groups": {"all": {"name": "All", "fixtures": [0]}}}))
        assert mod.export_to_workspace(str(groups), str(src), str(out)) == 1
    data = out.read_bytes()
    assert wf.has_doctype(data) and b"ns0:" not in data
    ET.fromstring(data)


def test_a_routine_save_holds_the_doctype_back_while_a_definition_is_missing(ws, monkeypatch):
    """The startup fix skips such a file (#352); a scene or tempo save mustn't
    then add the DOCTYPE behind its back, or QLC+'s next start stops at the
    load-error dialog."""
    app_module, path = ws
    missing = [{"manufacturer": "Gone", "model": "Par", "mode": "", "problem": "definition", "fixtures": ["A"]}]
    monkeypatch.setattr(app_module, "_workspace_missing_fixtures", lambda data, **k: missing)
    tree = ET.ElementTree(ET.fromstring(path.read_bytes()))
    app_module._atomic_write_tree(tree)
    assert not wf.has_doctype(path.read_bytes())
    app_module._strip_workspace_to_fixtures(path)
    assert not wf.has_doctype(path.read_bytes())

    monkeypatch.setattr(app_module, "_workspace_missing_fixtures", lambda data, **k: [])
    app_module._atomic_write_tree(tree)        # the definition is there now
    assert wf.has_doctype(path.read_bytes())


def test_a_save_doesnt_reindex_the_fixture_library(ws, monkeypatch):
    app_module, path = ws
    seen = []
    monkeypatch.setattr(app_module, "_workspace_missing_fixtures",
                        lambda data, **k: seen.append(k.get("reload")) or [])
    app_module._atomic_write_tree(ET.ElementTree(ET.fromstring(path.read_bytes())))
    assert seen == [False]


# ── #453: large workspaces, names with spaces, an existing name ──

def _import(app_module, data: bytes, filename: str, name: str | None = None):
    import io
    app_module.app.config["TESTING"] = True
    form = {"workspace": (io.BytesIO(data), filename)}
    if name is not None:
        form["name"] = name
    resp = app_module.app.test_client().post("/api/workspaces/import", data=form,
                                             content_type="multipart/form-data")
    if resp.status_code == 503:
        pytest.skip("workspace import needs a local host")
    return resp


def test_import_takes_a_workspace_over_the_one_megabyte_request_limit(ws):
    pytest.importorskip("flask")
    app_module, path = ws
    big = BARE.replace(b"</Workspace>", b"<!--" + b"x" * (2 * 1024 * 1024) + b"--></Workspace>")
    assert len(big) > app_module.app.config["MAX_CONTENT_LENGTH"]
    resp = _import(app_module, big, "big.qxw")
    assert resp.status_code == 201, resp.get_data(as_text=True)[:300]
    assert (path.parent / "big.qxw").stat().st_size >= len(big)


def test_import_says_why_a_name_with_spaces_is_refused(ws):
    pytest.importorskip("flask")
    app_module, path = ws
    resp = _import(app_module, BARE, "gig.qxw", name="My Show")
    assert resp.status_code == 400
    error = resp.get_json()["error"]
    assert "My Show" in error and "spaces" in error
    assert not list(path.parent.glob("My*"))


def test_import_never_replaces_a_workspace_and_leaves_no_temp_file(ws):
    pytest.importorskip("flask")
    app_module, path = ws
    assert _import(app_module, BARE, "gig.qxw").status_code == 201
    first = (path.parent / "gig.qxw").read_bytes()
    again = _import(app_module, BARE.replace(b"</Workspace>", b"<!--2--></Workspace>"), "gig.qxw")
    assert again.status_code == 409
    assert (path.parent / "gig.qxw").read_bytes() == first
    assert sorted(p.name for p in path.parent.iterdir() if "gig" in p.name) == ["gig.qxw"]
