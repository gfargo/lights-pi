"""The fixture editor's routes: profiles on disk and the live channel test."""
import io
from pathlib import Path

import app as app_module
import fixture_definitions
import flash_layer
import pytest

SAMPLES = Path(__file__).parent.parent / "fixtures" / "qxf"


def _body(model="Par", channels=("Red", "Green"), **changes) -> dict:
    return {"profile": {
        "manufacturer": "Acme", "model": model, "type": "Color Changer",
        "channels": [{"name": name, "group": "Intensity"} for name in channels],
        "modes": [{"name": "m", "channels": list(channels)}],
        **changes,
    }}


@pytest.fixture
def editor(flask_client, monkeypatch):
    """The client, with the sample definitions as QLC+'s library."""
    monkeypatch.setattr(fixture_definitions, "SYSTEM_FIXTURE_DIR", SAMPLES)
    for name, empty in (("_index_built", False), ("_definition_cache", {}), ("_system_cache", {})):
        monkeypatch.setattr(fixture_definitions, name, empty)
    return flask_client[0]


def test_create_get_update_delete(editor):
    created = editor.post("/api/fixture_profiles", json=_body())
    assert created.status_code == 200, created.json
    profile_id = created.json["id"]
    assert profile_id == "Acme-Par.qxf"
    assert (fixture_definitions.USER_FIXTURE_DIR / profile_id).exists()
    # The console's labels see it at once
    assert fixture_definitions.get_mode("Acme", "Par", "m").channel_count() == 2

    listed = editor.get("/api/fixture_profiles").json
    assert [p["id"] for p in listed["profiles"]] == [profile_id]
    assert "Moving Head" in listed["options"]["types"]

    profile = editor.get(f"/api/fixture_profiles/files/{profile_id}").json["profile"]
    profile["modes"][0]["channels"].pop()
    updated = editor.put(f"/api/fixture_profiles/files/{profile_id}", json={"profile": profile})
    assert updated.status_code == 200, updated.json
    assert fixture_definitions.get_mode("Acme", "Par", "m").channel_count() == 1

    download = editor.get(f"/api/fixture_profiles/files/{profile_id}?download=1")
    assert download.data.startswith(b"<?xml") and "attachment" in download.headers["Content-Disposition"]

    assert editor.delete(f"/api/fixture_profiles/files/{profile_id}").status_code == 200
    assert fixture_definitions.get_definition("Acme", "Par") is None
    assert editor.get(f"/api/fixture_profiles/files/{profile_id}").status_code == 404


def test_an_invalid_profile_is_not_saved(editor):
    response = editor.post("/api/fixture_profiles", json=_body(modes=[{"name": "m", "channels": ["Blue"]}]))
    assert response.status_code == 400
    assert "isn't defined" in response.json["error"]
    assert response.json["issues"][0]["where"] == "modes[0].channels[0]"
    assert editor.get("/api/fixture_profiles").json["profiles"] == []


@pytest.mark.parametrize("body", [{}, {"profile": []}, {"profile": {"channels": 3}}])
def test_a_malformed_body_is_a_400(editor, body):
    assert editor.post("/api/fixture_profiles", json=body).status_code == 400


def test_one_profile_per_manufacturer_and_model(editor):
    assert editor.post("/api/fixture_profiles", json=_body()).status_code == 200
    assert editor.post("/api/fixture_profiles", json=_body()).status_code == 409
    other = editor.post("/api/fixture_profiles", json=_body("Wash")).json["id"]
    assert editor.put(f"/api/fixture_profiles/files/{other}", json=_body("Par")).status_code == 409


@pytest.mark.parametrize("profile_id", ["../default.qxw", "..%2F..%2Fapp.py", "nope.qxf"])
def test_only_listed_files_can_be_named(editor, profile_id):
    for method in ("get", "put", "delete"):
        assert getattr(editor, method)(f"/api/fixture_profiles/files/{profile_id}").status_code in (404, 405)


def test_library_search_and_duplicate(editor):
    found = editor.get("/api/fixture_profiles/library?q=slimpar+56").json["fixtures"]
    assert [(f["manufacturer"], f["model"]) for f in found] == [("Chauvet", "SlimPAR 56")]
    copy = editor.post("/api/fixture_profiles/duplicate",
                       json={"manufacturer": "Chauvet", "model": "SlimPAR 56"})
    assert copy.status_code == 200, copy.json
    assert copy.json["overrides_library"] is True
    assert (fixture_definitions.USER_FIXTURE_DIR / copy.json["id"]).read_bytes() == (
        SAMPLES / "Chauvet-SlimPAR-56.qxf").read_bytes()

    renamed = editor.post("/api/fixture_profiles/duplicate",
                          json={"manufacturer": "Chauvet", "model": "SlimPAR 56", "new_model": "SlimPAR 56 mine"})
    assert renamed.json["profile"]["model"] == "SlimPAR 56 mine" and renamed.json["overrides_library"] is False
    again = editor.post("/api/fixture_profiles/duplicate",
                        json={"manufacturer": "Chauvet", "model": "SlimPAR 56"})
    assert again.status_code == 409
    missing = editor.post("/api/fixture_profiles/duplicate", json={"manufacturer": "No", "model": "Such"})
    assert missing.status_code == 404


def test_import(editor):
    data = (SAMPLES / "Chauvet-SlimPAR-Pro-H-USB.qxf").read_bytes()

    def upload(content, query=""):
        return editor.post(f"/api/fixture_profiles/import{query}", content_type="multipart/form-data",
                           data={"file": (io.BytesIO(content), "export.qxf")})

    assert upload(data).status_code == 200
    assert upload(data).status_code == 409
    assert upload(data, "?replace=1").status_code == 200
    assert len(editor.get("/api/fixture_profiles").json["profiles"]) == 1
    assert upload(b"<html/>").status_code == 400
    assert upload(b"").status_code == 400
    assert editor.post("/api/fixture_profiles/import").status_code == 400


def test_deleting_a_profile_in_use_needs_force(editor):
    # "Generic RGB" is patched in the test workspace and not in the library
    body = _body("RGB", channels=("Red", "Green", "Blue"), manufacturer="Generic")
    body["profile"]["modes"][0]["name"] = "RGB"
    saved = editor.post("/api/fixture_profiles", json=body).json
    assert saved["patched"] == ["Test RGB"] and saved["patch_warnings"] == []
    url = f"/api/fixture_profiles/files/{saved['id']}"
    refused = editor.delete(url)
    assert refused.status_code == 409 and refused.json["patched"] == ["Test RGB"]
    assert editor.delete(f"{url}?force=1").status_code == 200


def test_apply_restarts_qlc_in_a_new_process(editor, monkeypatch):
    monkeypatch.setattr(app_module, "_workspace_missing_fixtures", lambda workspace: [])
    calls = []
    monkeypatch.setattr(app_module.HOST, "can", lambda capability: True)
    monkeypatch.setattr(app_module, "_restart_qlc",
                        lambda **kwargs: calls.append(kwargs) or {"success": True})
    assert editor.post("/api/fixture_profiles/apply").status_code == 200
    assert calls == [{"fresh": True}]


def test_apply_where_qlc_cannot_be_restarted(editor, monkeypatch):
    monkeypatch.setattr(app_module.HOST, "can", lambda capability: False)
    assert editor.post("/api/fixture_profiles/apply").status_code == 409


# ── Live channel test ──

@pytest.fixture
def rig(editor, monkeypatch):
    """The client and a DMX bus that remembers what was written."""
    bus: dict = {2: 40, 3: 50}   # "Test RGB" is at DMX 2-4

    async def send(commands):
        # As the real one does: through the flash layer, then to QLC+.
        for command in app_module._flash.filter_commands(commands):
            _, channel, value = command.split("|")
            bus[int(channel)] = int(value)

    monkeypatch.setattr(app_module, "_qlc_send_commands", send)
    monkeypatch.setattr(app_module, "_flash", flash_layer.FlashLayer())
    monkeypatch.setattr(app_module, "get_current_channel_values",
                        lambda max_ch=None: {ch: bus.get(ch, 0) for ch in range(1, max_ch + 1)})
    monkeypatch.setattr(app_module, "_channel_test", None)
    yield editor, bus
    app_module._channel_test_drop()


def _drive(client, channel, value, fixture_id=2):
    return client.post("/api/fixture_test", json={"fixture_id": fixture_id, "channel": channel, "value": value})


def test_channel_test_drives_one_channel_and_puts_it_back(rig):
    client, bus = rig
    assert _drive(client, 0, 200).json["address"] == 2
    assert _drive(client, 0, 220).status_code == 200
    assert bus[2] == 220
    assert app_module._channel_test_look() == {2: 40}
    # Moving to another channel releases the first
    assert _drive(client, 1, 99).status_code == 200
    assert (bus[2], bus[3]) == (40, 99)
    assert client.delete("/api/fixture_test").json == {"success": True, "active": False}
    assert (bus[2], bus[3]) == (40, 50)
    assert app_module._channel_test is None


def test_release_leaves_a_channel_something_else_set(rig):
    client, bus = rig
    _drive(client, 0, 200)
    bus[2] = 7      # a scene or a fader got there
    client.delete("/api/fixture_test")
    assert bus[2] == 7


def test_blackout_ends_the_test_without_relighting(rig):
    client, bus = rig
    _drive(client, 0, 0)
    assert client.post("/api/blackout", json={}).status_code == 200
    client.delete("/api/fixture_test")
    assert bus[2] == 0


def test_a_group_blackout_elsewhere_leaves_the_test_to_release(rig):
    client, bus = rig
    assert client.post("/api/groups", json={"name": "dimmers", "fixtures": [1]}).status_code == 200
    _drive(client, 0, 200)
    assert client.post("/api/blackout", json={"groups": ["dimmers"]}).status_code == 200
    client.delete("/api/fixture_test")
    assert (bus[1], bus[2]) == (0, 40)


def test_a_channel_that_cannot_be_read_is_not_touched(rig, monkeypatch):
    client, bus = rig
    monkeypatch.setattr(app_module, "get_current_channel_values", lambda max_ch=None: {1: 0})
    assert _drive(client, 0, 200).status_code == 503
    assert bus[2] == 40


def test_the_lease_releases_an_abandoned_test(rig):
    client, bus = rig
    _drive(client, 0, 200)
    timer = app_module._channel_test["timer"]
    assert timer.interval == app_module.CHANNEL_TEST_LEASE_S
    assert client.post("/api/fixture_test", json={"keepalive": True}).json["active"] is True
    assert app_module._channel_test["timer"] is not timer
    app_module._channel_test["timer"].function(*app_module._channel_test["timer"].args)
    assert bus[2] == 40 and app_module._channel_test is None
    assert client.post("/api/fixture_test", json={"keepalive": True}).json["active"] is False


@pytest.mark.parametrize("body", [
    {}, {"fixture_id": 2, "channel": 0}, {"fixture_id": 2, "channel": 0, "value": 256},
    {"fixture_id": 99, "channel": 0, "value": 1}, {"fixture_id": 2, "channel": -1, "value": 1},
])
def test_channel_test_refuses_bad_requests(rig, body):
    client, bus = rig
    assert client.post("/api/fixture_test", json=body).status_code == 400
    assert bus == {2: 40, 3: 50}


def test_a_test_under_a_held_flash_puts_the_level_underneath_back(rig):
    client, bus = rig
    app_module._flash.press({2: 255}, current={2: 40})
    bus[2] = 255
    assert _drive(client, 0, 100).status_code == 200
    assert bus[2] == 255                      # the flash stays on top
    client.delete("/api/fixture_test")
    assert app_module._flash.release_all()[2] == 40


def test_apply_refuses_to_restart_qlc_over_a_missing_definition(editor, monkeypatch):
    restarts = []
    monkeypatch.setattr(app_module.HOST, "can", lambda capability: True)
    monkeypatch.setattr(app_module, "_restart_qlc",
                        lambda **kwargs: restarts.append(kwargs) or {"success": True})
    missing = [{"manufacturer": "Acme", "model": "Gone", "mode": "", "problem": "definition", "fixtures": ["A"]}]
    monkeypatch.setattr(app_module, "_workspace_missing_fixtures", lambda workspace: missing)
    refused = editor.post("/api/fixture_profiles/apply")
    assert refused.status_code == 409 and "Acme Gone" in refused.json["error"]
    assert restarts == []
    assert editor.post("/api/fixture_profiles/apply", json={"force": True}).status_code == 200
    assert restarts == [{"fresh": True}]


def test_an_edit_through_the_api_keeps_the_rest_of_the_file(editor):
    """Heads, ActsOn, aliases and colours the editor didn't touch come back
    as they were; the one it did is saved."""
    data = (SAMPLES / "American-DJ-WiFly-Bar-QA5.qxf").read_bytes()
    imported = editor.post("/api/fixture_profiles/import", content_type="multipart/form-data",
                           data={"file": (io.BytesIO(data), "bar.qxf")}).json
    url = f"/api/fixture_profiles/files/{imported['id']}"
    profile = editor.get(url).json["profile"]
    colour = next(c for c in profile["channels"] if c["name"] == "Color Macros")["capabilities"][1]
    assert (colour["preset"], colour["res1"]) == ("ColorMacro", "#ff0000")
    colour["res1"] = "#ee0000"
    saved = editor.put(url, json={"profile": profile})
    assert saved.status_code == 200, saved.json
    written = (fixture_definitions.USER_FIXTURE_DIR / imported["id"]).read_bytes()
    assert written == data.replace(b'Res1="#ff0000">Red<', b'Res1="#ee0000">Red<')


def test_options_and_gobos(editor, monkeypatch, tmp_path):
    options = editor.get("/api/fixture_profiles").json["options"]
    assert options["resources"]["ColorDoubleMacro"] == {"kind": "colors", "units": None}
    assert options["resources"]["StrobeFreqRange"] == {"kind": "range", "units": "Hz"}

    (tmp_path / "gobos" / "Others").mkdir(parents=True)
    (tmp_path / "gobos" / "Others" / "open.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    monkeypatch.setattr(fixture_definitions, "SYSTEM_FIXTURE_DIR", tmp_path / "fixtures")
    assert editor.get("/api/fixture_profiles/gobos").json == {"gobos": ["Others/open.svg"]}
    image = editor.get("/api/fixture_profiles/gobos/Others/open.svg")
    assert image.status_code == 200 and image.mimetype == "image/svg+xml"
    assert "default-src 'none'" in image.headers["Content-Security-Policy"]
    for name in ("Others/missing.svg", "../fixtures/x.qxf", "..%2F..%2Fapp.py"):
        assert editor.get(f"/api/fixture_profiles/gobos/{name}").status_code == 404


def test_import_keeps_a_file_with_faults_so_the_editor_can_fix_them(editor):
    """A colour QLC+ can't read is an error the editor shows, not a reason
    to refuse the file: the import is the only way into the editor."""
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE FixtureDefinition>
<FixtureDefinition xmlns="http://www.qlcplus.org/FixtureDefinition">
 <Creator><Name>OFL</Name><Version>1</Version><Author>x</Author></Creator>
 <Manufacturer>Acme</Manufacturer><Model>Macro</Model><Type>Color Changer</Type>
 <Channel Name="Colour"><Group Byte="0">Colour</Group>
  <Capability Min="0" Max="255" Preset="ColorMacro" Res1="not-a-colour">Odd</Capability>
 </Channel>
 <Mode Name="1ch"><Channel Number="0">Colour</Channel></Mode>
</FixtureDefinition>"""
    resp = editor.post("/api/fixture_profiles/import", content_type="multipart/form-data",
                       data={"file": (io.BytesIO(xml), "export.qxf")})
    assert resp.status_code == 200, resp.get_json()
    assert any(i["level"] == "error" for i in resp.json["issues"])
