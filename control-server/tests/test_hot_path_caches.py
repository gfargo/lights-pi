"""The workspace is parsed once per version of the file, QLC+ reconnects
back off, and a snapshot's manifest is read without the whole zip."""
import io
import json
import os
import shutil
import zipfile
from pathlib import Path

import app as app_module
import show_snapshot

_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "sample.qxw"


class TestWorkspaceRootCache:
    def setup(self, monkeypatch, tmp_path):
        ws = tmp_path / "ws.qxw"
        shutil.copyfile(_FIXTURE, ws)
        monkeypatch.setattr(app_module, "WORKSPACE_PATH", ws)
        monkeypatch.setattr(app_module, "_workspace_root_cache", None)
        parses = []
        real = app_module.ET.parse
        monkeypatch.setattr(app_module.ET, "parse", lambda *a, **k: parses.append(1) or real(*a, **k))
        return ws, parses

    def test_repeat_reads_parse_once(self, monkeypatch, tmp_path):
        _ws, parses = self.setup(monkeypatch, tmp_path)
        first = app_module.get_workspace_fixtures()
        assert first and app_module.get_workspace_fixtures() == first
        assert app_module._workspace_root() is app_module._workspace_root()
        assert len(parses) == 1

    def test_fixture_dicts_are_fresh_each_call(self, monkeypatch, tmp_path):
        self.setup(monkeypatch, tmp_path)
        app_module.get_workspace_fixtures()[0]["name"] = "scribbled"
        assert app_module.get_workspace_fixtures()[0]["name"] != "scribbled"

    def test_fixture_dicts_are_built_once_per_parse(self, monkeypatch, tmp_path):
        ws, _parses = self.setup(monkeypatch, tmp_path)
        built = []
        real = app_module._fixture_to_dict
        monkeypatch.setattr(app_module, "_fixture_to_dict", lambda f: built.append(1) or real(f))
        first = app_module.get_workspace_fixtures()
        for _ in range(3):
            assert app_module.get_workspace_fixtures() == first
        assert len(built) == len(first)
        new = tmp_path / "new.qxw"
        new.write_text(_FIXTURE.read_text().replace("</Workspace>", "<!-- x --></Workspace>"))
        os.replace(new, ws)
        assert app_module.get_workspace_fixtures() == first
        assert len(built) == 2 * len(first)
        # An explicit root (an edit's own parse) is read as given.
        app_module.get_workspace_fixtures(app_module.ET.parse(ws).getroot())
        assert len(built) == 3 * len(first)

    def test_a_replaced_file_is_parsed_again(self, monkeypatch, tmp_path):
        ws, parses = self.setup(monkeypatch, tmp_path)
        before = app_module._workspace_root()
        new = tmp_path / "new.qxw"
        new.write_text(_FIXTURE.read_text().replace("</Workspace>", "<!-- x --></Workspace>"))
        os.replace(new, ws)                      # how every save lands
        assert app_module._workspace_root() is not before
        assert len(parses) == 2

    def test_another_workspace_path_is_not_served_from_cache(self, monkeypatch, tmp_path):
        _ws, parses = self.setup(monkeypatch, tmp_path)
        app_module._workspace_root()
        other = tmp_path / "other.qxw"
        shutil.copyfile(_FIXTURE, other)
        monkeypatch.setattr(app_module, "WORKSPACE_PATH", other)
        app_module._workspace_root()
        assert len(parses) == 2


class TestConnectBackoff:
    def test_wait_doubles_to_the_cap_and_logs_sparingly(self):
        state = {"retry_at": 0.0, "wait": 0.0, "logged_at": None}
        logged = [app_module._qlc_connect_failed(state, t) for t in (100.0, 100.5, 101.5, 103.5)]
        assert logged == [True, False, False, False]
        assert state["wait"] == 2.0 and state["retry_at"] == 105.5
        assert app_module._qlc_connect_failed(state, 110.0) is True     # 10 s since the last line


class TestSnapshotManifest:
    def make(self, tmp_path):
        path = tmp_path / "snap.zip"
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr(show_snapshot.MANIFEST, json.dumps({"format": show_snapshot.FORMAT, "name": "Friday"}))
            zf.writestr("big.bin", b"\\0" * 100_000)
        return path

    def test_reads_from_a_path_or_bytes(self, tmp_path):
        path = self.make(tmp_path)
        assert show_snapshot.read_manifest(path)["name"] == "Friday"
        assert show_snapshot.read_manifest(path.read_bytes())["name"] == "Friday"

    def test_bad_files_are_none(self, tmp_path):
        bad = tmp_path / "bad.zip"
        bad.write_bytes(b"not a zip")
        assert show_snapshot.read_manifest(bad) is None
        assert show_snapshot.read_manifest(tmp_path / "missing.zip") is None
        assert show_snapshot.read_manifest(io.BytesIO(b"").getvalue()) is None


def test_a_filtered_event_stream_subscribes_to_its_types_only(monkeypatch):
    """Filtering at the bus lets the stream go idle (so its heartbeat finds a
    closed client) while events it doesn't want keep flowing."""
    asked = []
    real = app_module.EVENT_BUS.subscribe

    def subscribe(types=None):
        asked.append(types)
        return real(types=types)

    monkeypatch.setattr(app_module.EVENT_BUS, "subscribe", subscribe)
    client = app_module.app.test_client()
    for url in ("/api/events?filter=scenes", "/api/events"):
        response = client.get(url, buffered=False)
        assert next(response.response).startswith(b": connected")
        response.close()
    assert asked == [{"scene_activated"}, None]
