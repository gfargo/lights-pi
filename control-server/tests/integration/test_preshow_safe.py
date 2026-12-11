"""The pre-show check only reads, and survives broken show data.

A fixture walk from another workspace never counts, an unreadable workspace
or misshapen store is a failed line rather than a 500, the read-back's test
writes aren't the show's DMX output, and bad request bodies are 400s.
"""
import json
import shutil

import app as _app
import pytest

_REAL_SEND = _app._qlc_send_commands


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


@pytest.fixture
def client(flask_client, monkeypatch):
    client, _recorded = flask_client
    import app as app_module
    import mock_dmx

    mock_dmx.reset()

    async def send(commands):
        mock_dmx.apply_commands(commands)

    monkeypatch.setattr(app_module, "MOCK_DMX", True)
    monkeypatch.setattr(app_module, "_mock_dmx", mock_dmx, raising=False)
    monkeypatch.setattr(app_module, "_qlc_send_commands", send)
    monkeypatch.setattr(app_module, "_preshow_system_facts",
                        lambda: {"power": None, "temp_c": None, "disk": None, "services": None, "wifi": None})
    monkeypatch.setattr(app_module, "_restart_qlc", lambda *a, **k: {"success": True})
    for name in ("_clock_check", "_storage_check", "_snapshot_check"):
        monkeypatch.setattr(app_module, name, lambda: {"status": "ok", "detail": "stubbed"})
    monkeypatch.setattr(app_module, "_local_ipv4_addresses", lambda: [])
    monkeypatch.setattr(app_module, "_preshow_walk", {"results": {}, "workspace": None})
    monkeypatch.setattr(app_module, "_healthz_status", lambda: ({
        "dmx_device": "usb:0403:6001", "qlc_ws": True, "qlc_bridge_ok": True,
        "workspace_loaded": True, "last_dmx_write_age_s": 1.0}, True))
    yield client
    mock_dmx.reset()


def _check(report, cid):
    return next(c for c in report["checks"] if c["id"] == cid)


def _walk_everything(client):
    report = _ok(client.get("/api/preshow"))
    for f in report["fixtures"]:
        _ok(client.post("/api/preshow/walk", json={"fixture_id": f["id"], "result": "pass"}))
    report = _ok(client.get("/api/preshow"))
    assert _check(report, "fixture_walk")["status"] == "ok"


class TestWalkBelongsToItsWorkspace:
    def test_switching_workspace_starts_the_walk_again(self, client, monkeypatch):
        import app as app_module
        monkeypatch.setattr(app_module, "IS_LOCAL", True)
        _walk_everything(client)
        shutil.copy(app_module.WORKSPACE_PATH, app_module.WORKSPACE_DIR / "other.qxw")
        _ok(client.post("/api/workspaces/other/load", json={"force": True}))
        report = _ok(client.get("/api/preshow"))
        assert _check(report, "fixture_walk")["status"] == "warn"
        assert all(f["walk"] is None for f in report["fixtures"])

    def test_a_walk_from_another_workspace_never_counts(self, client):
        """However the workspace changed (a restore, QLC+, a hand edit of the
        pointer), results recorded under another one are dropped."""
        import app as app_module
        _walk_everything(client)
        app_module._set_active_workspace_name("elsewhere")
        report = _ok(client.get("/api/preshow"))
        assert _check(report, "fixture_walk")["status"] == "warn"
        assert app_module._preshow_walk["results"] == {}

    def test_restore_starts_the_walk_again(self, client):
        _walk_everything(client)
        snap = _ok(client.post("/api/snapshots", json={"name": "Keep"}))["snapshot"]
        _ok(client.post(f"/api/snapshots/{snap['file']}/restore", json={"confirm": True}))
        report = _ok(client.get("/api/preshow"))
        assert _check(report, "fixture_walk")["status"] == "warn"


class TestUnreadableWorkspace:
    @pytest.fixture
    def broken(self, client):
        import app as app_module
        app_module.WORKSPACE_PATH.write_text("<Workspace><not closed")
        return client

    def test_preshow_reports_instead_of_500(self, broken, monkeypatch):
        import app as app_module
        monkeypatch.setattr(app_module, "_healthz_status", lambda: ({
            "dmx_device": "usb:0403:6001", "qlc_ws": True, "qlc_bridge_ok": True,
            "workspace_loaded": False, "last_dmx_write_age_s": 1.0}, False))
        report = _ok(broken.get("/api/preshow"))
        assert not report["ready"]
        assert _check(report, "workspace")["status"] == "fail"
        assert _check(report, "dmx_readback")["status"] == "skip"
        assert _check(report, "show_data")["status"] == "fail"

    def test_readback_route_skips(self, broken):
        d = _ok(broken.post("/api/diagnostics/dmx_readback"))
        assert d["status"] == "skip" and "can't be read" in d["detail"]

    def test_walk_says_why(self, broken):
        d = _ok(broken.post("/api/preshow/walk", json={"fixture_id": 1, "result": "pass"}), 409)
        assert "can't be read" in d["error"]


MISSHAPEN = [
    {"cue_lists": 5},
    {"cue_lists": [{"id": 1, "name": "A", "cues": 5}]},
    {"cue_lists": [{"id": 1, "name": "A", "cues": [{"at_ms": 0, "action": "blackout", "groups": 3}]}]},
    {"cue_lists": [{"id": 1, "name": "A", "cues": [{"at_ms": 1e999, "action": "generate_scene"},
                                                    {"at_ms": "soon", "action": "generate_scene"}]}]},
    [1, 2, 3],
]


class TestMisshapenStores:
    @pytest.mark.parametrize("data", MISSHAPEN)
    def test_findings_not_500(self, client, data):
        import app as app_module
        app_module.CUE_LISTS_FILE.write_text(json.dumps(data))
        d = _ok(client.get("/api/diagnostics/integrity"))
        assert d["status"] in ("fail", "warn", "ok")
        assert not any("Couldn't be checked" in f["message"] for f in d["findings"]), d["findings"]
        report = _ok(client.get("/api/preshow"))
        assert "checks" in report

    def test_groups_that_arent_a_list_are_a_finding(self, client):
        import app as app_module
        app_module.CUE_LISTS_FILE.write_text(json.dumps(MISSHAPEN[2]))
        d = _ok(client.get("/api/diagnostics/integrity"))
        assert any("its groups should be a list" in f["message"] for f in d["findings"])


class TestPreshowOnlyReads:
    def test_corrupt_cue_lists_stays_put(self, client):
        import app as app_module
        app_module.CUE_LISTS_FILE.write_text("{oops")
        first = _ok(client.get("/api/preshow"))
        assert app_module.CUE_LISTS_FILE.read_text() == "{oops"
        assert not list(app_module.CUE_LISTS_FILE.parent.glob("cue_lists.json.corrupt-*"))
        second = _ok(client.get("/api/preshow"))
        assert _check(first, "show_data") == _check(second, "show_data")
        assert _check(second, "show_data")["status"] == "fail"

    def test_ai_cues_still_found(self, client):
        import app as app_module
        app_module.CUE_LISTS_FILE.write_text(json.dumps({"cue_lists": [{"id": 3, "name": "Act 1", "cues": [
            {"at_ms": 500, "action": "generate_scene"}, {"at_ms": 0, "action": "blackout"}]}]}))
        report = _ok(client.get("/api/preshow"))
        line = _check(report, "ai_cues")
        assert "Cue 2 of “Act 1”" in line["detail"]


class TestReadbackIsNotOutput:
    def test_probe_writes_dont_touch_last_write(self, client, monkeypatch):
        """Through the real send path: the probe's writes leave "DMX output"
        as it was."""
        import app as app_module
        monkeypatch.setattr(app_module, "_qlc_send_commands", _REAL_SEND)   # on the mock bus
        monkeypatch.setattr(app_module, "_last_dmx_write_ts", None)
        d = _ok(client.post("/api/diagnostics/dmx_readback"))
        assert d["status"] == "ok", d
        assert app_module._last_dmx_write_ts is None

    def test_a_real_write_still_counts(self, client, monkeypatch):
        import app as app_module
        monkeypatch.setattr(app_module, "_qlc_send_commands", _REAL_SEND)
        monkeypatch.setattr(app_module, "_last_dmx_write_ts", None)
        app_module._qlc_run(app_module._qlc_send_commands(["CH|512|1"]))
        assert app_module._last_dmx_write_ts is not None


class TestBadBodies:
    @pytest.mark.parametrize("url", ["/api/preshow/walk", "/api/show/resume"])
    def test_json_array_is_400(self, client, url):
        assert client.post(url, json=[1, 2]).status_code == 400

    def test_huge_fixture_id_is_400(self, client):
        r = client.post("/api/preshow/walk", data='{"fixture_id": 1e999, "result": "pass"}',
                        content_type="application/json")
        assert r.status_code == 400

    def test_result_must_be_text(self, client):
        assert client.post("/api/preshow/walk", json={"fixture_id": 1, "result": ["pass"]}).status_code == 400


class TestAutoSnapshots:
    def test_a_user_snapshot_noted_auto_is_never_pruned(self, client, monkeypatch):
        import app as app_module
        monkeypatch.setattr(app_module, "SNAPSHOT_KEEP_AUTO", 1)
        mine = _ok(client.post("/api/snapshots", json={"name": "Mine", "note": "auto"}))["snapshot"]
        assert mine["auto"] is False and mine["note"] == "auto"
        for _ in range(3):
            app_module._snapshot_save("Before restoring x", auto=True)
        snaps = _ok(client.get("/api/snapshots"))["snapshots"]
        assert [s["file"] for s in snaps if s["file"] == mine["file"]]
        assert sum(1 for s in snaps if s["auto"]) == 1

    def test_older_automatic_snapshots_still_pruned(self, client, monkeypatch):
        """Snapshots from before the flag: note "auto" and the automatic name."""
        import app as app_module
        import show_snapshot
        monkeypatch.setattr(app_module, "SNAPSHOT_KEEP_AUTO", 1)
        files = app_module._snapshot_collect()
        app_module.SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        for i, name in enumerate(("Before restoring A", "Before restoring B", "My auto one")):
            data = show_snapshot.pack(name, files, created=1_700_000_000 + i, workspace_name="default",
                                      note="auto")
            # as an older version wrote it: no "auto" key in the manifest
            data = _drop_manifest_key(data, "auto")
            (app_module.SNAPSHOT_DIR / show_snapshot.file_name(name, 1_700_000_000 + i)).write_bytes(data)
        app_module._snapshot_prune_auto()
        names = sorted(s["name"] for s in _ok(client.get("/api/snapshots"))["snapshots"])
        assert names == ["Before restoring B", "My auto one"]


def _drop_manifest_key(data: bytes, key: str) -> bytes:
    import io
    import zipfile
    src = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for info in src.infolist():
            content = src.read(info)
            if info.filename == "manifest.json":
                manifest = json.loads(content)
                manifest.pop(key, None)
                content = json.dumps(manifest).encode()
            zf.writestr(info.filename, content)
    return out.getvalue()
