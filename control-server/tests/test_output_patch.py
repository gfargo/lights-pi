"""Output mode, the output patch and its routes (output_patch.py)."""
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import app
import output_patch
import pytest
from output_patch import PatchError

NS = "{http://www.qlcplus.org/Workspace}"
CONFIG_PAGE = (Path(__file__).parent / "fixtures" / "qlc_config.html").read_text()

WORKSPACE = b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE Workspace>
<Workspace xmlns="http://www.qlcplus.org/Workspace" CurrentWindow="VirtualConsole">
 <Engine>
  <InputOutputMap>
   <Universe Name="Universe 1" ID="0">
    <Input Plugin="MIDI" UID="pad" Line="0"/>
    <Output Plugin="DMX USB" UID="old" Line="0"/>
    <Feedback Plugin="MIDI" UID="pad" Line="0"/>
   </Universe>
   <Universe Name="Universe 2" ID="1"/>
  </InputOutputMap>
  <Fixture><ID>0</ID><Universe>0</Universe></Fixture>
  <Function ID="1" Type="Scene" Name="Warm"/>
 </Engine>
</Workspace>
"""


def _universes(workspace: bytes) -> dict:
    root = ET.fromstring(workspace)
    return {u.get("ID"): u for u in root.iter(f"{NS}Universe") if u.get("ID") is not None}


def _tags(universe) -> list:
    return [child.tag.removeprefix(NS) for child in universe]


# ── The mode ──

@pytest.mark.parametrize("value", [None, "", "live", " LIVE "])
def test_live_is_the_default_and_carries_no_banner(value):
    env = {"LIGHTS_OUTPUT_NOTE": "x", "LIGHTS_OUTPUT_LINK": "https://example.org"}
    if value is not None:
        env["LIGHTS_OUTPUT"] = value
    assert output_patch.output_settings(env) == {"mode": "live", "note": "", "link": ""}


def test_preview_with_note_and_link():
    settings = output_patch.output_settings({"LIGHTS_OUTPUT": "preview", "LIGHTS_OUTPUT_NOTE": " Venue day. ",
                                             "LIGHTS_OUTPUT_LINK": "https://example.org/why"})
    assert settings == {"mode": "preview", "note": "Venue day.", "link": "https://example.org/why"}


@pytest.mark.parametrize("link", ["javascript:alert(1)", "data:text/html,x", "example.org", "file:///etc/passwd"])
def test_a_link_that_is_not_http_is_dropped(link):
    assert output_patch.output_settings({"LIGHTS_OUTPUT": "preview", "LIGHTS_OUTPUT_LINK": link})["link"] == ""


def test_a_mistyped_mode_is_an_error_rather_than_live():
    with pytest.raises(ValueError, match="LIGHTS_OUTPUT"):
        output_patch.output_settings({"LIGHTS_OUTPUT": "previw"})


# ── QLC+'s configuration page ──

def test_parses_the_output_lines_and_the_live_patch():
    config = output_patch.parse_config_page(CONFIG_PAGE)
    plugins = {p["name"]: p["lines"] for p in config["plugins"]}
    assert list(plugins) == ["ArtNet", "DMX USB", "E1.31", "Loopback", "OSC"]
    assert plugins["ArtNet"][1] == {"line": 1, "name": "127.0.0.1"}
    assert plugins["DMX USB"] == [{"line": 0, "name": "DMX USB PRO - DMX Output 1 - (S/N: 02000001)"}]
    assert [u["universe"] for u in config["universes"]] == [0, 1, 2, 3]
    assert config["universes"][0] == {"universe": 0, "name": "Universe 1",
                                      "output": {"plugin": "E1.31", "line": 1, "name": "127.0.0.1"}}
    assert config["universes"][1]["output"] is None


def test_a_line_name_with_a_comma_keeps_its_position():
    # QLC+ splits its own list on commas, so the number is lost.
    page = ("<table><tr><td>U1</td><td><select onchange=\"ioChanged('OUTPUT', 0, this.value);\">"
            '<option value="None| -1">[None]  None</option>'
            '<option value="HID|0">[HID] First</option>'
            '<option value="HID| Inc">[HID] Acme</option>'
            "</select></td></tr></table>")
    assert output_patch.parse_config_page(page)["plugins"][0]["lines"][1] == {"line": 1, "name": "Acme"}


def test_another_page_is_refused():
    with pytest.raises(PatchError) as err:
        output_patch.parse_config_page("<html><body>401 Unauthorized</body></html>")
    assert err.value.status == 502


# ── Requests and lines ──

@pytest.mark.parametrize("body", [
    None, [], {}, {"universe": -1, "plugin": None}, {"universe": "0", "plugin": None},
    {"universe": True, "plugin": None}, {"universe": 0}, {"universe": 0, "plugin": "ArtNet"},
    {"universe": 0, "plugin": "ArtNet", "line": -1}, {"universe": 0, "plugin": ""},
    {"universe": 0, "plugin": "DMX USB", "line": 0, "parameters": {"outputIP": "2.0.0.1"}},
    {"universe": 0, "plugin": "ArtNet", "line": 0, "parameters": {"nope": "1"}},
    {"universe": 0, "plugin": "ArtNet", "line": 0, "parameters": {"outputIP": 'a"><x'}},
    {"universe": 0, "plugin": "ArtNet", "line": 0, "parameters": {"outputUni": 1.5}},
    {"universe": 0, "plugin": "ArtNet", "line": 0, "parameters": [1]},
])
def test_bad_patch_requests(body):
    with pytest.raises(PatchError) as err:
        output_patch.parse_patch_request(body)
    assert err.value.status == 400


def test_parameters_become_strings():
    wanted = output_patch.parse_patch_request(
        {"universe": 1, "plugin": "E1.31", "line": 0, "parameters": {"multicast": False, "universe": 7}})
    assert wanted["parameters"] == {"multicast": "0", "universe": "7"}
    assert not wanted["unpatch"]


def test_unpatch_request():
    assert output_patch.parse_patch_request({"universe": 2, "plugin": None})["unpatch"]


def test_a_line_is_found_by_serial_name_or_number():
    plugins = [{"name": "DMX USB", "lines": [{"line": 0, "name": "Pro (S/N: AAA)"},
                                             {"line": 1, "name": "Pro (S/N: BBB)"}]}]
    assert output_patch.resolve_line(plugins, {"serial": "bbb"})["line"] == 1
    # The name wins over a stale number.
    assert output_patch.resolve_line(plugins, {"plugin": "DMX USB", "name": "Pro (S/N: BBB)", "line": 0})["line"] == 1
    assert output_patch.resolve_line(plugins, {"plugin": "DMX USB", "line": 0}) == {
        "plugin": "DMX USB", "line": 0, "name": "Pro (S/N: AAA)"}
    with pytest.raises(PatchError) as err:
        output_patch.resolve_line(plugins, {"serial": "CCC"})
    assert err.value.status == 404 and "S/N: AAA" in str(err.value)
    with pytest.raises(PatchError):
        output_patch.resolve_line(plugins, {"plugin": "ArtNet", "line": 0})


def test_the_only_usb_line_answers_to_any_serial():
    # An ENTTEC Pro gives QLC+ its widget serial, not its USB one.
    plugins = [{"name": "DMX USB", "lines": [{"line": 0, "name": "Pro (S/N: 02000001)"}]}]
    assert output_patch.resolve_line(plugins, {"serial": "EN000001"})["line"] == 0


def test_patch_commands_leave_one_output():
    output = {"plugin": "DMX USB", "line": 2}
    assert output_patch.patch_commands(1, 0, output) == ["QLC+IO|OUTPUT|1|DMX USB|2"]
    assert output_patch.patch_commands(1, 2, output) == ["QLC+IO|OUTPUT|1|None|0"] * 2 + ["QLC+IO|OUTPUT|1|DMX USB|2"]
    assert output_patch.patch_commands(1, 0, None) == ["QLC+IO|OUTPUT|1|None|0"]


# ── The workspace ──

def test_set_output_replaces_the_patch_and_keeps_the_rest():
    updated = output_patch.set_output(WORKSPACE, 0, {"plugin": "ArtNet", "line": 2, "name": "192.0.2.11",
                                                     "parameters": {"outputIP": "192.0.2.50"}})
    universe = _universes(updated)["0"]
    assert _tags(universe) == ["Input", "Output", "Feedback"]
    output = universe.find(f"{NS}Output")
    assert output.attrib == {"Plugin": "ArtNet", "UID": "192.0.2.11", "Line": "2"}
    assert output.find(f"{NS}PluginParameters").attrib == {"outputIP": "192.0.2.50"}
    assert b"<!DOCTYPE Workspace>" in updated and b'Name="Warm"' in updated
    assert output_patch.read_universes(updated)[0]["outputs"] == [
        {"plugin": "ArtNet", "line": 2, "name": "192.0.2.11", "parameters": {"outputIP": "192.0.2.50"}}]


def test_set_output_adds_missing_universes_and_unpatches():
    patched = output_patch.set_output(WORKSPACE, 3, {"plugin": "E1.31", "line": 0, "name": "192.0.2.10"})
    assert sorted(_universes(patched)) == ["0", "1", "2", "3"]
    assert output_patch.output_count(patched, 3) == 1
    assert output_patch.output_count(output_patch.set_output(patched, 0, None), 0) == 0


def test_set_output_refuses_a_file_it_cannot_read():
    with pytest.raises(PatchError) as err:
        output_patch.set_output(b"<not xml", 0, None)
    assert err.value.status == 409


def test_preview_copy_removes_outputs_and_feedback_only():
    copy = output_patch.preview_copy(WORKSPACE)
    universes = _universes(copy)
    assert _tags(universes["0"]) == ["Input"]
    assert sorted(universes) == ["0", "1", "2", "3"]
    assert b'Name="Warm"' in copy
    # /loadProject needs the DOCTYPE and a final newline.
    assert b"<!DOCTYPE Workspace>" in copy and copy.endswith(b"\n")


def test_preview_copy_always_has_an_io_map():
    # Without one QLC+ keeps the patch it restored at start-up.
    plain = (b'<Workspace xmlns="http://www.qlcplus.org/Workspace"><Engine>'
             b"<Fixture><Universe>5</Universe></Fixture></Engine></Workspace>")
    assert len(_universes(output_patch.preview_copy(plain))) == 6


@pytest.mark.parametrize("broken", [None, b"", b"<half", b"<Workspace/>"])
def test_preview_copy_of_an_unreadable_file_is_blank(broken):
    copy = output_patch.preview_copy(broken)
    assert len(_universes(copy)) == 4
    assert b"<Output" not in copy


def test_preview_commands_clear_every_universe():
    commands = output_patch.preview_commands(WORKSPACE)
    for universe in range(4):
        assert f"QLC+IO|OUTPUT|{universe}|None|0" in commands
        assert f"QLC+IO|FB|{universe}|None|0" in commands
    assert output_patch.preview_commands(None) == output_patch.preview_commands(b"<half")


# ── Routes ──

@pytest.fixture
def client():
    app.app.config["TESTING"] = True
    with app.app.test_client() as c:
        yield c


@pytest.fixture
def rig(monkeypatch, tmp_path):
    """A workspace in a temp folder and a QLC+ that lists the saved page;
    collects the WebSocket commands sent."""
    workspace = tmp_path / "default.qxw"
    workspace.write_bytes(WORKSPACE)
    monkeypatch.setattr(app, "WORKSPACE_PATH", workspace)
    monkeypatch.setattr(app, "WORKSPACE_DIR", tmp_path)
    monkeypatch.setattr(app, "_qlc_output_lines", lambda: output_patch.parse_config_page(CONFIG_PAGE))
    sent = []

    async def send(commands):
        sent.extend(commands)

    monkeypatch.setattr(app, "_qlc_send_commands", send)
    monkeypatch.setattr(app, "_qlc_run", lambda coro, timeout=10: _drive(coro))
    return workspace, sent


def _drive(coro):
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    raise AssertionError("the coroutine waited")


@pytest.fixture
def preview(monkeypatch):
    monkeypatch.setattr(app, "OUTPUT", {"mode": "preview", "note": "Venue day.", "link": ""})
    monkeypatch.setattr(app, "OUTPUT_PREVIEW", True)


@pytest.mark.parametrize("body", [{"universe": 0, "plugin": "DMX USB", "line": 0},
                                  {"universe": 0, "plugin": None}, {}])
def test_preview_answers_409_and_changes_nothing(client, rig, preview, body):
    workspace, sent = rig
    response = client.post("/api/output/patch", json=body)
    assert response.status_code == 409
    assert "DMX output is off" in response.get_json()["error"]
    assert sent == [] and workspace.read_bytes() == WORKSPACE


def test_status_carries_the_banner(client, preview):
    assert client.get("/api/status").get_json()["output"] == {"mode": "preview", "note": "Venue day.", "link": ""}


def test_status_is_live_by_default(client):
    assert client.get("/api/status").get_json()["output"]["mode"] == "live"


def test_patch_goes_to_qlc_and_the_workspace(client, rig):
    workspace, sent = rig
    autostart = workspace.with_name("autostart.qxw")
    autostart.write_bytes(WORKSPACE)
    response = client.post("/api/output/patch", json={"universe": 0, "serial": "02000001"})
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["applied"]
    assert sent == ["QLC+IO|OUTPUT|0|None|0", "QLC+IO|OUTPUT|0|DMX USB|0"]
    saved = output_patch.read_universes(workspace.read_bytes())[0]["outputs"]
    assert saved == [{"plugin": "DMX USB", "line": 0,
                      "name": "DMX USB PRO - DMX Output 1 - (S/N: 02000001)", "parameters": {}}]
    assert autostart.read_bytes() == workspace.read_bytes()
    assert client.get("/api/output").get_json()["universes"][0]["outputs"] == saved


def test_parameters_are_applied_by_reloading(client, rig, monkeypatch):
    workspace, sent = rig
    reloads = []
    monkeypatch.setattr(app, "_restart_qlc", lambda: reloads.append(workspace.read_bytes()) or {"success": True})
    response = client.post("/api/output/patch", json={"universe": 1, "plugin": "ArtNet", "line": 2,
                                                      "parameters": {"outputIP": "192.0.2.50"}})
    assert response.get_json()["applied"] is True
    assert sent == [] and len(reloads) == 1 and b'outputIP="192.0.2.50"' in reloads[0]


@pytest.mark.parametrize("body,status", [({"universe": 9, "plugin": None}, 404),
                                         ({"universe": 0, "plugin": "ArtNet", "line": 40}, 404),
                                         ({"universe": 0}, 400)])
def test_patch_errors_change_nothing(client, rig, body, status):
    workspace, sent = rig
    assert client.post("/api/output/patch", json=body).status_code == status
    assert sent == [] and workspace.read_bytes() == WORKSPACE


def test_a_qlc_that_does_not_take_it_leaves_the_file(client, rig, monkeypatch):
    workspace, _ = rig

    def fail(coro, timeout=10):
        coro.close()
        raise TimeoutError

    monkeypatch.setattr(app, "_qlc_run", fail)
    assert client.post("/api/output/patch", json={"universe": 0, "plugin": None}).status_code == 502
    assert workspace.read_bytes() == WORKSPACE


def test_patching_again_keeps_the_saved_parameters(client, rig, monkeypatch):
    workspace, sent = rig
    reloads = []
    monkeypatch.setattr(app, "_restart_qlc", lambda: reloads.append(1) or {"success": True})
    wanted = {"universe": 1, "plugin": "ArtNet", "line": 2}
    client.post("/api/output/patch", json={**wanted, "parameters": {"outputIP": "192.0.2.50"}})

    again = client.post("/api/output/patch", json=wanted).get_json()
    assert again["output"]["parameters"] == {"outputIP": "192.0.2.50"}
    assert b'outputIP="192.0.2.50"' in workspace.read_bytes()

    cleared = client.post("/api/output/patch", json={**wanted, "parameters": {}}).get_json()
    assert cleared["output"]["parameters"] == {} and b"outputIP" not in workspace.read_bytes()
    assert sent == [] and len(reloads) == 3        # QLC+ only learns parameters by loading


def test_saved_parameters_belong_to_one_line():
    output = {"plugin": "ArtNet", "line": 2, "name": "192.0.2.11"}
    patched = output_patch.set_output(WORKSPACE, 1, {**output, "parameters": {"outputUni": "3"}})
    assert output_patch.saved_parameters(patched, 1, output) == {"outputUni": "3"}
    assert output_patch.saved_parameters(patched, 0, output) == {}
    assert output_patch.saved_parameters(patched, 1, {**output, "name": "127.0.0.1"}) == {}
    assert output_patch.parse_patch_request({"universe": 1, **output})["parameters"] is None


@pytest.mark.parametrize("can_restart,restarted,marker_stays", [(True, True, False), (True, False, True),
                                                                 (False, False, False)])
def test_live_after_preview_restarts_qlc(tmp_path, monkeypatch, can_restart, restarted, marker_stays):
    calls = []
    monkeypatch.setattr(app, "WORKSPACE_DIR", tmp_path)
    monkeypatch.setattr(app, "_restart_qlc", lambda: calls.append(1) or {"success": restarted})
    monkeypatch.setattr(app.HOST, "can", lambda capability: can_restart)
    app._repatch_after_preview()
    assert calls == []                      # preview was never used
    app._preview_mark_unpatched()
    app._repatch_after_preview()
    assert calls == [1] and (tmp_path / app.PREVIEW_MARKER).exists() is marker_stays


def test_the_preview_keeper_never_waits_long(monkeypatch):
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 6:
            raise KeyboardInterrupt

    def refuse(coro, timeout=10):
        coro.close()
        raise OSError

    monkeypatch.setattr(app, "time", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(app, "_qlc_ws", None)
    monkeypatch.setattr(app, "_preview_refresh_unpatch", lambda: None)
    monkeypatch.setattr(app, "_qlc_run", refuse)
    with pytest.raises(KeyboardInterrupt):
        app._preview_keeper_loop()
    assert max(waits) == app.PREVIEW_RETRY_MAX_S == 2.0


def test_lines_route(client, rig):
    body = client.get("/api/output/lines").get_json()
    assert body["success"] and body["universes"][0]["output"]["plugin"] == "E1.31"


def test_lines_without_a_qlc(client, monkeypatch):
    monkeypatch.setattr(app, "MOCK_DMX", True)
    assert client.get("/api/output/lines").status_code == 503


def test_interfaces_route_without_pyserial(client, monkeypatch):
    monkeypatch.setattr(app.dmx_discovery, "serial_ports", lambda: None)
    monkeypatch.setattr(app.dmx_discovery, "sysfs_usb", lambda root: [])
    assert client.get("/api/output/interfaces").get_json() == {"success": True, "serial_ports": False,
                                                               "interfaces": []}


def test_scan_route_polls_from_qlcs_addresses(client, rig, monkeypatch):
    seen = {}

    def scan(local_ips, timeout):
        seen.update(local=local_ips, timeout=timeout)
        return [{"ip": "192.0.2.50"}]

    monkeypatch.setattr(app.dmx_discovery, "scan_artnet", scan)
    monkeypatch.setattr(app.dmx_discovery, "default_ipv4", lambda: None)
    assert client.post("/api/output/artnet/scan", json={"timeout_s": 0.5}).get_json()["nodes"] == [{"ip": "192.0.2.50"}]
    assert seen["timeout"] == 0.5 and "192.0.2.11" in seen["local"]
    assert client.post("/api/output/artnet/scan", json={"timeout_s": 60}).status_code == 400
