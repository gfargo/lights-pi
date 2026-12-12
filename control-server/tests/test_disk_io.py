"""_disk_io: slow file work (an fsync on the Pi's SD card) leaves the hub
only when it is called on the hub's own thread under eventlet (#413). On any
other thread it runs inline, because handing work to eventlet's pool from the
QLC+ loop thread or a native thread would switch greenlets across threads."""
import app as app_module


def _route(monkeypatch, *, hub_ident, here, eventlet):
    calls = []
    monkeypatch.setattr(app_module, "_hub_thread_ident", hub_ident)
    monkeypatch.setattr(app_module, "_native_ident", lambda: here)
    monkeypatch.setattr(app_module, "_eventlet_active", lambda: eventlet)
    monkeypatch.setattr(app_module, "_run_blocking", lambda fn, *a: calls.append("pool") or fn(*a))
    result = app_module._disk_io(lambda x: x * 2, 21)
    return result, calls


def test_on_the_hub_under_eventlet_it_goes_to_the_pool(monkeypatch):
    assert _route(monkeypatch, hub_ident=7, here=7, eventlet=True) == (42, ["pool"])


def test_on_another_thread_it_runs_inline(monkeypatch):
    # The QLC+ loop thread, a pool worker or a native callback thread.
    assert _route(monkeypatch, hub_ident=7, here=8, eventlet=True) == (42, [])


def test_before_the_hub_is_known_it_runs_inline(monkeypatch):
    assert _route(monkeypatch, hub_ident=None, here=7, eventlet=True) == (42, [])


def test_without_eventlet_it_runs_inline(monkeypatch):
    assert _route(monkeypatch, hub_ident=7, here=7, eventlet=False) == (42, [])


def test_the_workspace_write_goes_through_it(monkeypatch, tmp_path):
    import xml.etree.ElementTree as ET
    ws = tmp_path / "workspace.qxw"
    ws.write_text("<Workspace/>")
    monkeypatch.setattr(app_module, "WORKSPACE_PATH", ws)
    seen = []
    monkeypatch.setattr(app_module, "_disk_io", lambda fn, *a: seen.append(fn.__name__) or fn(*a))
    app_module._atomic_write_tree(ET.ElementTree(ET.fromstring("<Workspace><Engine/></Workspace>")))
    assert seen == ["_write_tree_file"]
    assert "<Engine />" in ws.read_text()
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".qlc-ws-")]   # no temp file left
