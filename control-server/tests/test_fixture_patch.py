"""Adding fixtures to the workspace (fixture_patch.py) and POST /api/fixtures."""
import xml.etree.ElementTree as ET
from pathlib import Path

import app
import fixture_patch as fp
import pytest
import workspace_file
from fixture_definitions import FixtureChannel, FixtureDefinition, FixtureMode
from output_patch import PatchError

NS = "{http://www.qlcplus.org/Workspace}"

WORKSPACE = b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE Workspace>
<Workspace xmlns="http://www.qlcplus.org/Workspace" CurrentWindow="VirtualConsole">
 <Engine>
  <InputOutputMap>
   <Universe Name="Universe 1" ID="0"/>
  </InputOutputMap>
  <Fixture>
   <Manufacturer>Generic</Manufacturer>
   <Model>Generic RGB</Model>
   <Mode>RGB</Mode>
   <ID>3</ID>
   <Name>Wash</Name>
   <Universe>0</Universe>
   <Address>9</Address>
   <Channels>3</Channels>
  </Fixture>
  <Function ID="1" Type="Scene" Name="Warm">
   <FixtureVal ID="3">0,255,1,128</FixtureVal>
  </Function>
 </Engine>
 <VirtualConsole>
  <Frame/>
 </VirtualConsole>
</Workspace>
"""

EMPTY = (b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE Workspace>\n'
         b'<Workspace xmlns="http://www.qlcplus.org/Workspace" CurrentWindow="VirtualConsole">\n'
         b' <Engine>\n </Engine>\n <VirtualConsole>\n  <Frame/>\n </VirtualConsole>\n</Workspace>\n')

WASH = {"id": 3, "name": "Wash", "universe": 0, "address": 9, "channels": 3,
        "manufacturer": "Generic", "model": "Generic RGB", "mode": "RGB"}


def wanted(**over):
    return {"manufacturer": "Chauvet", "model": "SlimPAR 56", "mode": "3-Ch", "universe": 0,
            "address": 1, "count": 1, "name": "", **over}


# ── the request ──

def test_a_request_needs_the_definition_universe_and_address():
    assert fp.parse_add_request({"manufacturer": " Chauvet ", "model": "SlimPAR 56", "mode": "3-Ch",
                                 "universe": 0, "address": 1}) == wanted()


@pytest.mark.parametrize("change", [{"address": 0}, {"address": 513}, {"universe": -1}, {"count": 0},
                                    {"count": 65}, {"address": True}, {"address": "1"}, {"model": ""},
                                    {"mode": None}, {"name": "x" * 121}])
def test_a_bad_request_is_refused(change):
    body = {"manufacturer": "Chauvet", "model": "SlimPAR 56", "mode": "3-Ch", "universe": 0, "address": 1,
            **change}
    with pytest.raises(PatchError) as e:
        fp.parse_add_request(body)
    assert e.value.status == 400


def test_a_request_that_isnt_json_is_refused():
    with pytest.raises(PatchError):
        fp.parse_add_request(None)


# ── placing them ──

def test_fixtures_go_one_after_another_with_new_ids():
    added = fp.place([WASH], wanted(address=13, count=3, name="Par"), 3)
    assert [(f["id"], f["name"], f["address"]) for f in added] == [(4, "Par 1", 12), (5, "Par 2", 15),
                                                                    (6, "Par 3", 18)]


def test_one_fixture_is_named_after_its_model():
    assert fp.place([], wanted(), 3)[0]["name"] == "SlimPAR 56"
    assert fp.place([], wanted(), 3)[0]["id"] == 0


def test_an_overlap_is_refused_and_names_the_fixture():
    with pytest.raises(PatchError) as e:
        fp.place([WASH], wanted(address=8, count=1), 3)
    assert e.value.status == 409
    assert "Wash" in str(e.value) and "10 to 12" in str(e.value)


def test_a_fixture_in_another_universe_is_no_overlap():
    assert fp.place([WASH], wanted(universe=1, address=10), 3)[0]["universe"] == 1


def test_running_past_512_is_refused_with_how_many_fit():
    with pytest.raises(PatchError) as e:
        fp.place([], wanted(address=505, count=3), 3)
    assert e.value.status == 409 and "2 fit" in str(e.value)


def test_a_universe_qlc_doesnt_have_is_refused():
    with pytest.raises(PatchError) as e:
        fp.place([], wanted(universe=4), 3, universes=4)
    assert e.value.status == 404


def test_the_next_free_address_skips_what_is_patched():
    assert fp.next_free_address([WASH], 0, 3) == 1
    assert fp.next_free_address([WASH], 0, 10) == 13
    assert fp.next_free_address([WASH], 1, 10) == 1
    assert fp.next_free_address([], 0, 600) is None


# ── the workspace ──

def test_new_fixtures_are_saved_after_the_old_ones_and_the_rest_is_untouched():
    added = fp.place([WASH], wanted(address=13, count=2), 3)
    data = fp.add_to_workspace(WORKSPACE, added)
    engine = ET.fromstring(data).find(f"{NS}Engine")
    tags = [child.tag.removeprefix(NS) for child in engine]
    assert tags == ["InputOutputMap", "Fixture", "Fixture", "Fixture", "Function"]
    new = engine.findall(f"{NS}Fixture")[1]
    assert {c.tag.removeprefix(NS): c.text for c in new} == {
        "Manufacturer": "Chauvet", "Model": "SlimPAR 56", "Mode": "3-Ch", "ID": "4", "Name": "SlimPAR 56 1",
        "Universe": "0", "Address": "12", "Channels": "3"}
    assert workspace_file.has_doctype(data)
    assert b'<FixtureVal ID="3">0,255,1,128</FixtureVal>' in data
    assert b"\n  <Fixture>\n   <Manufacturer>Chauvet</Manufacturer>" in data


def test_an_empty_workspace_takes_fixtures():
    data = fp.add_to_workspace(EMPTY, fp.place([], wanted(), 3))
    fixtures = app.get_workspace_fixtures(ET.fromstring(data))
    assert [(f["model"], f["address"], f["channels"]) for f in fixtures] == [("SlimPAR 56", 0, 3)]
    assert data.endswith(b"</Workspace>\n")


def test_an_unreadable_workspace_is_refused():
    with pytest.raises(PatchError) as e:
        fp.add_to_workspace(b"not xml", [])
    assert e.value.status == 409


# ── POST /api/fixtures ──

PAR = FixtureDefinition("Chauvet", "SlimPAR 56", "Color Changer", {
    "3-Ch": FixtureMode("3-Ch", [FixtureChannel(i, n, None, None, None, None) for i, n in
                                 enumerate(("Red", "Green", "Blue"))])}, {}, Path("par.qxf"))


@pytest.fixture
def client():
    app.app.config["TESTING"] = True
    with app.app.test_client() as c:
        yield c


@pytest.fixture
def rig(monkeypatch, tmp_path):
    workspace = tmp_path / "default.qxw"
    workspace.write_bytes(WORKSPACE)
    (tmp_path / "autostart.qxw").write_bytes(WORKSPACE)
    monkeypatch.setattr(app, "WORKSPACE_PATH", workspace)
    monkeypatch.setattr(app, "WORKSPACE_DIR", tmp_path)
    monkeypatch.setattr(app.fixture_definitions, "get_definition",
                        lambda manufacturer, model: PAR if model.lower() == "slimpar 56" else None)
    reloads = []
    monkeypatch.setattr(app, "_restart_qlc", lambda: reloads.append(workspace.read_bytes()) or {"success": True})
    return workspace, reloads


BODY = {"manufacturer": "Chauvet", "model": "slimpar 56", "mode": "3-Ch", "universe": 0, "address": 1,
        "count": 2}


def test_adding_saves_both_files_and_loads_the_workspace_again(client, rig):
    workspace, reloads = rig
    response = client.post("/api/fixtures", json=BODY)
    assert response.status_code == 201, response.get_json()
    body = response.get_json()
    assert body["applied"] is True
    assert [(f["id"], f["model"], f["address"]) for f in body["fixtures"]] == [(4, "SlimPAR 56", 0),
                                                                              (5, "SlimPAR 56", 3)]
    saved = workspace.read_bytes()
    assert saved == (workspace.parent / "autostart.qxw").read_bytes()
    assert reloads == [saved]
    assert [f["id"] for f in app.get_workspace_fixtures(ET.fromstring(saved))] == [3, 4, 5]


def test_a_reload_that_fails_still_keeps_the_fixtures(client, rig, monkeypatch):
    workspace, _ = rig
    monkeypatch.setattr(app, "_restart_qlc", lambda: {"success": False})
    body = client.post("/api/fixtures", json=BODY).get_json()
    assert body["success"] and body["applied"] is False and "Restart QLC+" in body["warning"]
    assert b"SlimPAR 56" in workspace.read_bytes()


@pytest.mark.parametrize("change, status, words", [
    ({"model": "Nothing"}, 404, "no fixture called"),
    ({"mode": "7-Ch"}, 404, "'3-Ch'"),
    ({"address": 9}, 409, "overlaps Wash"),
    ({"universe": 1}, 404, "universes 1 to 1"),
    ({"address": "one"}, 400, "whole number"),
])
def test_what_cant_be_added_changes_nothing(client, rig, change, status, words):
    workspace, reloads = rig
    response = client.post("/api/fixtures", json={**BODY, **change})
    assert response.status_code == status
    assert words in response.get_json()["error"]
    assert workspace.read_bytes() == WORKSPACE and reloads == []


def test_without_a_workspace_there_is_nothing_to_add_to(client, rig):
    workspace, _ = rig
    workspace.unlink()
    response = client.post("/api/fixtures", json=BODY)
    assert response.status_code == 409 and "no workspace" in response.get_json()["error"]
