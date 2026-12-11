"""DMX read-back, response times and show data integrity through the routes."""
import json

import pytest


@pytest.fixture
def client(flask_client, monkeypatch):
    client, _recorded = flask_client
    import app as app_module
    import mock_dmx

    # A rig that keeps what it's sent: writes land on the mock bus and
    # getChannelsValues reads it back, as QLC+ would.
    mock_dmx.reset()

    async def send(commands):
        mock_dmx.apply_commands(commands)

    monkeypatch.setattr(app_module, "MOCK_DMX", True)
    monkeypatch.setattr(app_module, "_mock_dmx", mock_dmx, raising=False)
    monkeypatch.setattr(app_module, "_qlc_send_commands", send)
    monkeypatch.setattr(app_module, "_preshow_system_facts",
                        lambda: {"power": None, "temp_c": None, "disk": None, "services": None, "wifi": None})
    monkeypatch.setattr(app_module, "_local_ipv4_addresses", lambda: [])
    monkeypatch.setattr(app_module, "_preshow_walk", {"results": {}, "workspace": None})
    for name in ("_qlc_latency", "_qlc_probe_failures", "_hub_lag"):
        getattr(app_module, name).clear()
    yield client
    mock_dmx.reset()


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


class TestReadback:
    def test_writes_only_an_unused_channel_and_restores_it(self, client):
        import mock_dmx
        mock_dmx.apply_commands(["CH|512|7"])
        d = _ok(client.post("/api/diagnostics/dmx_readback"))
        assert d["status"] == "ok" and d["channel"] == 512, d
        assert [s["wrote"] for s in d["steps"]] == [0x5A, 0xA5]
        assert all(s["read"] == s["wrote"] for s in d["steps"])
        assert d["before"] == 7 and d["restored"] is True
        bus = mock_dmx.snapshot()
        assert bus["0/511"] == 7
        # Patched channels (1-4 in the test workspace) were never written.
        assert not any(k in bus for k in ("0/0", "0/1", "0/2", "0/3"))

    def test_mismatch_fails(self, client, monkeypatch):
        import app as app_module

        async def swallow(commands):
            pass  # QLC+ ignores the write

        monkeypatch.setattr(app_module, "_qlc_send_commands", swallow)
        d = _ok(client.post("/api/diagnostics/dmx_readback"))
        assert d["status"] == "fail" and not d["success"]
        assert "QLC+ output 0" in d["detail"]


class TestResponseTimes:
    def test_probe_and_summary(self, client):
        d = _ok(client.get("/api/diagnostics/response_times?probe=3"))
        assert len(d["probed_ms"]) == 3 and all(v is not None for v in d["probed_ms"])
        assert d["qlc"]["count"] == 3 and d["verdict"]["status"] == "ok"
        assert d["hub"]["count"] == 0

    def test_failures_count(self, client, monkeypatch):
        import app as app_module

        async def boom():
            raise TimeoutError

        monkeypatch.setattr(app_module, "_qlc_probe_async", boom)
        d = _ok(client.get("/api/diagnostics/response_times?probe=3"))
        assert d["probed_ms"] == [None, None, None]
        assert d["qlc_failures"] == 3 and d["verdict"]["status"] == "fail"


class TestIntegrity:
    def test_clean_then_broken(self, client):
        import app as app_module
        d = _ok(client.get("/api/diagnostics/integrity"))
        assert d["status"] == "ok" and d["counts"]["fixtures"] == 2

        app_module.CUE_STACKS_FILE.write_text(json.dumps({"stacks": [{"id": 1, "name": "Act 1", "cues": [
            {"number": 1, "look": {"scene_id": "4242"}}]}]}))
        d = _ok(client.get("/api/diagnostics/integrity"))
        assert d["status"] == "fail"
        assert any("4242" in f["message"] for f in d["findings"])

    def test_unreadable_file_is_left_in_place(self, client):
        import app as app_module
        app_module.PALETTES_FILE.write_text("{oops")
        d = _ok(client.get("/api/diagnostics/integrity"))
        assert d["status"] == "fail"
        # The scan reads raw text; it must not move the file aside like the loaders do.
        assert app_module.PALETTES_FILE.read_text() == "{oops"
        assert not list(app_module.PALETTES_FILE.parent.glob("palettes.json.corrupt-*"))

    def test_quarantined_file_warns(self, client):
        import app as app_module
        (app_module.EFFECTS_FILE.parent / "effects.json.corrupt-20261120-193045").write_text("x")
        d = _ok(client.get("/api/diagnostics/integrity"))
        assert d["status"] == "warn"


class TestPreshowLines:
    def test_new_lines_in_preshow(self, client, monkeypatch):
        import app as app_module
        monkeypatch.setattr(app_module, "_healthz_status", lambda: ({
            "dmx_device": "usb:0403:6001", "qlc_ws": True, "qlc_bridge_ok": True,
            "workspace_loaded": True, "last_dmx_write_age_s": 1.0}, True))
        report = _ok(client.get("/api/preshow"))
        by_id = {c["id"]: c for c in report["checks"]}
        assert by_id["dmx_readback"]["status"] == "ok"
        assert by_id["dmx_readback"]["detail"].startswith("Channel 512 (unused)")
        assert by_id["show_data"]["status"] == "ok"
        # The pre-show check takes one fresh QLC+ timing.
        assert by_id["response_times"]["status"] == "ok"
        assert by_id["response_times"]["detail"].startswith("QLC+ answers in")

        app_module.CUE_STACKS_FILE.write_text(json.dumps({"stacks": [{"id": 1, "name": "Act 1", "cues": [
            {"number": 1, "look": {"scene_id": "4242"}}]}]}))
        report = _ok(client.get("/api/preshow"))
        assert not report["ready"]
        assert any(p.startswith("Show data: 1 problem") for p in report["problems"])

    def test_wrongly_shaped_store_fails_the_line_not_the_route(self, client):
        import app as app_module
        app_module.PALETTES_FILE.write_text(json.dumps({"palettes": [
            {"id": 1, "name": "P", "scope": ["front"], "values": {"1": 5}}]}))
        app_module.CUE_LISTS_FILE.write_text(json.dumps({"cue_lists": 5}))
        d = _ok(client.get("/api/diagnostics/integrity"))
        assert d["status"] == "fail" and d["fails"] == 2
        by_id = {c["id"]: c for c in _ok(client.get("/api/preshow"))["checks"]}
        assert by_id["show_data"]["status"] == "fail"

    def test_integrity_crash_is_a_failed_line(self, client, monkeypatch):
        import app as app_module

        def boom():
            raise RuntimeError("disk on fire")
        monkeypatch.setattr(app_module, "_integrity_report", boom)
        by_id = {c["id"]: c for c in _ok(client.get("/api/preshow"))["checks"]}
        assert by_id["show_data"]["status"] == "fail"
        assert "disk on fire" in by_id["show_data"]["detail"]


class TestSystemChecks:
    def test_storage_write_test_and_snapshot(self, client):
        import app as app_module
        d = _ok(client.get("/api/diagnostics/system_checks"))
        assert d["storage"]["write_test"]["ok"] is True
        assert not list(app_module.WORKSPACE_DIR.glob(".selftest-*"))
        assert d["snapshot"]["status"] == "warn" and "No show snapshot" in d["snapshot"]["detail"]

        _ok(client.post("/api/snapshots", json={"name": "Opening night"}))
        d = _ok(client.get("/api/diagnostics/system_checks"))
        assert d["snapshot"]["status"] == "ok" and "Opening night" in d["snapshot"]["detail"]

        app_module.CUE_STACKS_FILE.write_text('{"stacks": [], "next_id": 2}')
        d = _ok(client.get("/api/diagnostics/system_checks"))
        assert d["snapshot"]["status"] == "warn" and d["snapshot"]["changed"] == ["Cue stacks"]

    def test_snapshot_matches_an_older_one_after_restore(self, client, monkeypatch):
        import app as app_module
        _ok(client.post("/api/snapshots", json={"name": "Show"}))
        app_module.CUE_STACKS_FILE.write_text('{"stacks": [], "next_id": 9}')
        # The automatic snapshot a restore makes holds the edit; the show
        # then matches the older "Show" again.
        app_module._snapshot_save("Before restore", auto=True)
        app_module.CUE_STACKS_FILE.unlink()
        d = app_module._snapshot_check()
        assert d["status"] == "ok" and d["matched"]["name"] == "Show"

    def test_version_from_stamp(self, client, monkeypatch, tmp_path):
        import app as app_module
        stamp = tmp_path / ".deployed.json"
        stamp.write_text('{"describe": "v2.27.0", "commit": "abc", "branch": "main", "deployed_at": 1}')
        monkeypatch.setattr(app_module, "DEPLOY_STAMP_FILE", stamp)
        d = _ok(client.get("/api/diagnostics/version?latest=v2.28.0"))
        assert d["deployed"]["tag"] == "v2.27.0" and d["status"] == "warn"
        assert d["releases_repo"]
        assert _ok(client.get("/api/diagnostics/version?latest=v2.27.0"))["status"] == "ok"

    def test_preshow_lines(self, client, monkeypatch):
        import app as app_module
        monkeypatch.setattr(app_module, "_healthz_status", lambda: ({
            "dmx_device": "usb:0403:6001", "qlc_ws": True, "qlc_bridge_ok": True,
            "workspace_loaded": True, "last_dmx_write_age_s": 1.0}, True))
        monkeypatch.setattr(app_module, "_clock_check", lambda: {"status": "warn", "detail": "Not set"})
        ids = {c["id"]: c for c in _ok(client.get("/api/preshow"))["checks"]}
        assert ids["sd_card"]["status"] == "ok"
        assert ids["clock"]["status"] == "warn"
        assert ids["snapshot"]["status"] == "warn"
