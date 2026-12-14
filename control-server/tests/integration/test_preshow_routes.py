"""#143 through the real routes: the pre-show check, the fixture walk, and
show snapshots (save, list, download, upload, restore, delete)."""
import io
import json
import zipfile

import pytest

SCENE_XML = (
    '<Function ID="0" Type="Scene" Name="placeholder" Path="Tests">'
    '<Speed FadeIn="0" FadeOut="0" Duration="0"/>'
    '<FixtureVal ID="1">0,200</FixtureVal>'
    "</Function>"
)


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


@pytest.fixture
def client(flask_client, monkeypatch):
    client, _recorded = flask_client
    import app as app_module
    # Off the Pi: no vcgencmd, systemd or nmcli; never restart QLC+.
    monkeypatch.setattr(app_module, "_preshow_system_facts",
                        lambda: {"power": None, "temp_c": None, "disk": None, "services": None, "wifi": None})
    monkeypatch.setattr(app_module, "_restart_qlc", lambda: {"success": True})
    # Clock, SD card and snapshot lines have their own tests (test_diagnostics_probes.py).
    for name in ("_clock_check", "_storage_check", "_snapshot_check"):
        monkeypatch.setattr(app_module, name, lambda: {"status": "ok", "detail": "stubbed"})
    monkeypatch.setattr(app_module, "_local_ipv4_addresses", lambda: ["10.0.0.5"])
    monkeypatch.setattr(app_module, "_preshow_walk", {"results": {}, "workspace": None})
    return client


class TestPreshow:
    def test_report_and_walk(self, client, monkeypatch):
        import app as app_module
        monkeypatch.setattr(app_module, "_healthz_status", lambda: ({
            "dmx_device": "usb:0403:6001", "qlc_ws": True, "qlc_bridge_ok": True,
            "workspace_loaded": True, "last_dmx_write_age_s": 1.0}, True))
        report = _ok(client.get("/api/preshow"))
        ids = [f["id"] for f in report["fixtures"]]
        assert ids and report["addresses"] == ["10.0.0.5"]
        walk = next(c for c in report["checks"] if c["id"] == "fixture_walk")
        assert walk["status"] == "warn" and report["ready"]

        for fid in ids:
            _ok(client.post("/api/preshow/walk", json={"fixture_id": fid, "result": "pass"}))
        report = _ok(client.get("/api/preshow"))
        assert report["summary"] == "Ready" and all(f["walk"] == "pass" for f in report["fixtures"])

        _ok(client.post("/api/preshow/walk", json={"fixture_id": ids[0], "result": "fail"}))
        report = _ok(client.get("/api/preshow"))
        assert not report["ready"] and report["problems"][0].startswith("Fixture walk")

        _ok(client.post("/api/preshow/walk", json={"reset": True}))
        assert all(f["walk"] is None for f in _ok(client.get("/api/preshow"))["fixtures"])

    def test_walk_validation(self, client):
        assert client.post("/api/preshow/walk", json={}).status_code == 400
        assert client.post("/api/preshow/walk", json={"fixture_id": 999, "result": "pass"}).status_code == 404
        assert client.post("/api/preshow/walk", json={"fixture_id": 1, "result": "meh"}).status_code in (400, 404)

    def test_flags_missing_dmx(self, client, monkeypatch):
        import app as app_module
        monkeypatch.setattr(app_module, "_healthz_status", lambda: ({
            "dmx_device": False, "qlc_ws": True, "qlc_bridge_ok": True,
            "workspace_loaded": True, "last_dmx_write_age_s": None}, True))
        report = _ok(client.get("/api/preshow"))
        assert not report["ready"] and report["problems"][0].startswith("DMX interface")


def _state(client):
    """Everything a snapshot should carry, as the API reports it."""
    import app as app_module
    return {
        "scenes": sorted(s["name"] for s in app_module.get_workspace_scenes()),
        "groups": sorted(_ok(client.get("/api/groups"))["groups"]),
        "cue_lists": sorted(c["name"] for c in _ok(client.get("/api/cue_lists"))["cue_lists"]),
        "cue_stacks": sorted(s["name"] for s in _ok(client.get("/api/cue_stacks"))["cue_stacks"]),
        "midi": len(_ok(client.get("/api/midi/mappings"))["mappings"]),
        "osc": _ok(client.get("/api/osc"))["feedback"]["mode"],
        "stage": _ok(client.get("/api/stage_layout")).get("room"),
        "chat_tools": _ok(client.get("/api/chat/tools"))["preset"],
    }


class TestSnapshots:
    def test_restore_puts_every_edit_back(self, client):
        # A show: one of everything.
        _ok(client.post("/api/groups", json={"name": "front", "fixtures": [1]}))
        _ok(client.post("/api/cue_lists", json={"name": "Intro", "cues": [{"at": "0:00", "action": "blackout"}]}))
        _ok(client.post("/api/cue_stacks", json={"name": "Act 1", "cues": [
            {"number": 1, "look": {"values": {"1": 255}}}]}))
        _ok(client.post("/api/midi/mappings", json={"input": {"type": "note", "number": 40},
                                                    "action": {"type": "blackout"}}))
        _ok(client.post("/api/osc/settings", json={"mode": "off", "host": "", "port": 9000}))
        _ok(client.post("/api/stage_layout", json={"room": {"width": 20, "height": 12}, "positions": {}}))
        _ok(client.put("/api/chat/tools", json={"preset": "builder"}))
        before = _state(client)

        snap = _ok(client.post("/api/snapshots", json={"name": "Opening night"}))["snapshot"]
        assert snap["name"] == "Opening night" and "Cue stacks" in snap["contents"]

        # A series of edits to every piece.
        _ok(client.post("/api/scenes/save", json={"name": "Added later", "path": "Tests", "scene_xml": SCENE_XML}))
        _ok(client.delete("/api/groups/front"))
        _ok(client.post("/api/groups", json={"name": "back", "fixtures": [1]}))
        cl_id = _ok(client.get("/api/cue_lists"))["cue_lists"][0]["id"]
        _ok(client.delete(f"/api/cue_lists/{cl_id}"))
        _ok(client.post("/api/cue_stacks", json={"name": "Act 2", "cues": []}))
        mid = _ok(client.get("/api/midi/mappings"))["mappings"][0]["id"]
        _ok(client.delete(f"/api/midi/mappings/{mid}"))
        _ok(client.post("/api/osc/settings", json={"mode": "sender", "host": "", "port": 9000}))
        _ok(client.post("/api/stage_layout", json={"room": {"width": 5, "height": 5}, "positions": {}}))
        _ok(client.put("/api/chat/tools", json={"preset": "operator"}))
        assert _state(client) != before

        refused = client.post(f"/api/snapshots/{snap['file']}/restore", json={})
        assert refused.status_code == 400
        result = _ok(client.post(f"/api/snapshots/{snap['file']}/restore", json={"confirm": True}))
        assert result["restored"] == "Opening night" and result["qlc_restarted"]
        assert _state(client) == before

        # The show from just before the restore was kept, so the restore can be undone.
        listed = _ok(client.get("/api/snapshots"))["snapshots"]
        assert {s["name"] for s in listed} == {"Opening night", "Before restoring Opening night"}
        auto = next(s for s in listed if s["note"] == "auto")
        _ok(client.post(f"/api/snapshots/{auto['file']}/restore", json={"confirm": True}))
        assert "Added later" in _state(client)["scenes"]

    def test_restore_writes_the_workspace_under_the_save_lock(self, client, monkeypatch):
        """A save still waiting on its fsync (#413) must not land the old
        workspace on top of a restore: restore takes the lock saves hold."""
        import app as app_module

        snap = _ok(client.post("/api/snapshots", json={"name": "Opening night"}))["snapshot"]
        write = app_module._write_file_atomic
        held = []

        def recording(path, data):
            if str(path).endswith(".qxw"):
                held.append(app_module._WORKSPACE_LOCK._is_owned())
            return write(path, data)

        monkeypatch.setattr(app_module, "_write_file_atomic", recording)
        _ok(client.post(f"/api/snapshots/{snap['file']}/restore", json={"confirm": True}))
        assert held and all(held)

    def test_restore_keeps_this_devices_output_patch(self, client):
        import app as app_module
        ws = app_module.WORKSPACE_PATH

        def patch(plugin):
            text = ws.read_text()
            start, end = text.find("<InputOutputMap"), text.find("</InputOutputMap>")
            block = f'<InputOutputMap><Universe Name="U1" ID="0"><Output Plugin="{plugin}" Line="0"/></Universe>'
            if start < 0:
                text = text.replace("<Engine>", f"<Engine>{block}</InputOutputMap>", 1)
            else:
                text = text[:start] + block + text[end:]
            ws.write_text(text)

        patch("ArtNet")
        snap = _ok(client.post("/api/snapshots", json={"name": "Laptop"}))["snapshot"]
        patch("DMX USB")                                   # now on a device wired differently
        result = _ok(client.post(f"/api/snapshots/{snap['file']}/restore", json={"confirm": True}))
        assert result["output_patch_kept"]
        assert "DMX USB" in ws.read_text() and "ArtNet" not in ws.read_text()
        # The restored show still counts as saved in that snapshot.
        _, files, _ = app_module.show_snapshot.unpack((app_module.SNAPSHOT_DIR / snap["file"]).read_bytes())
        current, saved = app_module.show_snapshot.comparable(app_module._snapshot_collect(), files)
        assert current["workspace.qxw"] == saved["workspace.qxw"]

        result = _ok(client.post(f"/api/snapshots/{snap['file']}/restore",
                                 json={"confirm": True, "keep_output_patch": False}))
        assert not result["output_patch_kept"] and "ArtNet" in ws.read_text()

    def test_custom_fixtures_travel_with_the_show(self, client):
        import app as app_module
        import fixture_definitions
        fixture = app_module.get_workspace_fixtures()[0]
        folder = fixture_definitions.USER_FIXTURE_DIR
        folder.mkdir(parents=True)

        def qxf(model, extra=""):
            return (f'<FixtureDefinition xmlns="http://www.qlcplus.org/FixtureDefinition">'
                    f'<Manufacturer>{fixture["manufacturer"]}</Manufacturer><Model>{model}</Model>{extra}'
                    f'</FixtureDefinition>')

        mine = folder / "mine.qxf"
        mine.write_text(qxf(fixture["model"]))
        (folder / "unused.qxf").write_text(qxf("Not in this show"))
        snap = _ok(client.post("/api/snapshots", json={"name": "Custom"}))["snapshot"]
        assert "Custom fixture definitions" in snap["contents"]
        _, files, _ = app_module.show_snapshot.unpack((app_module.SNAPSHOT_DIR / snap["file"]).read_bytes())
        assert [m for m in files if m.startswith("fixtures/")] == ["fixtures/mine.qxf"]

        mine.unlink()                                      # a device that lacks it
        result = _ok(client.post(f"/api/snapshots/{snap['file']}/restore", json={"confirm": True}))
        assert result["fixtures_installed"] == 1 and mine.read_text() == qxf(fixture["model"])
        assert (folder / "unused.qxf").exists()            # nothing is removed
        assert fixture_definitions.get_definition(fixture["manufacturer"], fixture["model"])

        mine.write_text(qxf(fixture["model"], "<Type>Other</Type>"))      # edited since
        result = _ok(client.post(f"/api/snapshots/{snap['file']}/restore", json={"confirm": True}))
        assert result["fixtures_installed"] == 1 and mine.read_text() == qxf(fixture["model"])
        assert "Other" in (folder / "mine.qxf.bak").read_text()

    def test_download_upload_delete(self, client):
        snap = _ok(client.post("/api/snapshots", json={"name": "Keep"}))["snapshot"]
        download = client.get(f"/api/snapshots/{snap['file']}")
        assert download.status_code == 200 and download.mimetype == "application/zip"
        data = download.get_data()

        dup = client.post("/api/snapshots/upload", data={"file": (io.BytesIO(data), "x.zip")},
                          content_type="multipart/form-data")
        assert dup.status_code == 409                                   # already here
        _ok(client.delete(f"/api/snapshots/{snap['file']}"))
        assert client.get(f"/api/snapshots/{snap['file']}").status_code == 404
        up = _ok(client.post("/api/snapshots/upload", data={"file": (io.BytesIO(data), "x.zip")},
                             content_type="multipart/form-data"))
        assert up["snapshot"]["name"] == "Keep"

    def test_bad_uploads_and_names(self, client):
        junk = client.post("/api/snapshots/upload", data={"file": (io.BytesIO(b"nope"), "x.zip")},
                           content_type="multipart/form-data")
        assert junk.status_code == 400
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("manifest.json", json.dumps({"format": "lights-pi-show", "version": 1}))
        nows = client.post("/api/snapshots/upload", data={"file": (io.BytesIO(buf.getvalue()), "x.zip")},
                           content_type="multipart/form-data")
        assert "no workspace" in nows.get_json()["error"]
        for bad in ("..%2Fapp.py", "x.zip", "20240101-000000-a.txt"):
            assert client.get(f"/api/snapshots/{bad}").status_code == 404
            assert client.post(f"/api/snapshots/{bad}/restore", json={"confirm": True}).status_code == 404
