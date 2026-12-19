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


# ── Renaming, moving and removing ──

RIG = b"""<?xml version="1.0" encoding="UTF-8"?>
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
  <Fixture>
   <Manufacturer>Generic</Manufacturer>
   <Model>Generic RGB</Model>
   <Mode>RGB</Mode>
   <ID>4</ID>
   <Name>Back</Name>
   <Universe>0</Universe>
   <Address>20</Address>
   <Channels>3</Channels>
  </Fixture>
  <FixtureGroup ID="0">
   <Name>All</Name>
   <Head X="0" Y="0" Fixture="3">0</Head>
   <Head X="1" Y="0" Fixture="4">0</Head>
  </FixtureGroup>
  <ChannelsGroup ID="0" Name="Reds" Value="0">3,0,4,0</ChannelsGroup>
  <Function ID="1" Type="Scene" Name="Warm">
   <FixtureVal ID="3">0,255,1,128</FixtureVal>
   <FixtureVal ID="4">0,10</FixtureVal>
  </Function>
  <Function ID="2" Type="Scene" Name="Only wash">
   <FixtureVal ID="3">2,255</FixtureVal>
  </Function>
  <Function ID="3" Type="EFX" Name="Circle">
   <Fixture>
    <ID>3</ID>
    <Head>0</Head>
   </Fixture>
   <Fixture>
    <ID>4</ID>
    <Head>0</Head>
   </Fixture>
  </Function>
 </Engine>
 <VirtualConsole>
  <Frame>
   <Slider ID="7">
    <Level>
     <ChannelValue Fixture="3">0</ChannelValue>
     <ChannelValue Fixture="4">0</ChannelValue>
    </Level>
   </Slider>
  </Frame>
 </VirtualConsole>
</Workspace>
"""

BACK = {"id": 4, "name": "Back", "universe": 0, "address": 20, "channels": 3,
        "manufacturer": "Generic", "model": "Generic RGB", "mode": "RGB"}


def test_an_edit_needs_something_to_change():
    assert fp.parse_edit_request({"name": " Stage left ", "address": 40}) == {"name": "Stage left", "address": 40}
    for body in ({}, {"mode": "RGBW"}, {"address": 0}, {"name": ""}, []):
        with pytest.raises(PatchError):
            fp.parse_edit_request(body)


def test_a_fixture_is_renamed_and_moved_and_the_rest_stays():
    updated, fixture = fp.edit_in_workspace(RIG, [WASH, BACK], 3, {"name": "Front", "address": 1})
    assert fixture == {**WASH, "name": "Front", "address": 0}
    after = {f["id"]: f for f in app.get_workspace_fixtures(ET.fromstring(updated))}
    assert after[3]["name"] == "Front" and after[3]["address"] == 0 and after[4] == BACK
    assert b'<FixtureVal ID="3">0,255,1,128</FixtureVal>' in updated


def test_a_fixture_can_move_onto_its_own_channels():
    _, fixture = fp.edit_in_workspace(RIG, [WASH, BACK], 3, {"address": 11})
    assert fixture["address"] == 10


@pytest.mark.parametrize("change, status, words", [
    ({"address": 19}, 409, "overlaps Back"),
    ({"address": 511}, 409, "runs past 512"),
    ({"universe": 2}, 404, "universes 1 to 1"),
])
def test_an_edit_that_doesnt_fit_is_refused(change, status, words):
    with pytest.raises(PatchError) as refused:
        fp.edit_in_workspace(RIG, [WASH, BACK], 3, change, universes=1)
    assert refused.value.status == status and words in str(refused.value)


def test_editing_or_removing_a_fixture_that_isnt_there_is_refused():
    with pytest.raises(PatchError) as refused:
        fp.edit_in_workspace(RIG, [WASH, BACK], 9, {"name": "x"})
    assert refused.value.status == 404
    with pytest.raises(PatchError) as refused:
        fp.remove_from_workspace(RIG, 9)
    assert refused.value.status == 404


def test_removing_a_fixture_takes_everything_that_pointed_at_it():
    updated, removed = fp.remove_from_workspace(RIG, 3)
    assert removed == {"scenes": 2, "effects": 1, "groups": 1, "channel_groups": 1, "sliders": 1}
    assert [f["id"] for f in app.get_workspace_fixtures(ET.fromstring(updated))] == [4]
    text = updated.decode()
    assert 'ID="3">' not in text.split("<Function")[1]          # no level left for fixture 3
    assert '<FixtureVal ID="4">0,10</FixtureVal>' in text
    assert 'Fixture="3"' not in text and 'Fixture="4"' in text
    assert ">4,0</ChannelsGroup>" in text
    efx = ET.fromstring(updated).find(f".//{NS}Function[@Type='EFX']")
    assert [f.findtext(f"{NS}ID") for f in efx.findall(f"{NS}Fixture")] == ["4"]
    # The scene left with no levels is still a scene, and the file still reads.
    assert ET.fromstring(updated).find(f".//{NS}Function[@ID='2']") is not None


def test_removing_keeps_the_rest_of_the_file_as_it_was():
    updated, _ = fp.remove_from_workspace(WORKSPACE, 3)
    assert b"  </InputOutputMap>\n  <Function" in updated
    assert b'<Function ID="1" Type="Scene" Name="Warm">\n  </Function>' in updated


def test_a_new_fixture_after_a_removal_gets_no_old_levels():
    updated, _ = fp.remove_from_workspace(RIG, 4)
    left = app.get_workspace_fixtures(ET.fromstring(updated))
    new = fp.place(left, {**wanted(), "address": 30}, 3)
    assert new[0]["id"] == 4 and b'ID="4"' not in updated


# ── PATCH and DELETE /api/fixtures/<id> ──

@pytest.fixture
def full_rig(rig, monkeypatch, tmp_path):
    workspace, reloads = rig
    workspace.write_bytes(RIG)
    (tmp_path / "autostart.qxw").write_bytes(RIG)
    groups = tmp_path / "groups.json"
    groups.write_text('{"groups": {"Front": {"fixtures": [3, 4]}, "Back": {"fixtures": [4]}}}')
    monkeypatch.setattr(app, "_groups_file", lambda: groups)
    layout = tmp_path / "stage_layout.json"
    layout.write_text('{"room": {}, "positions": {"3": {"x": 1, "y": 2}, "4": {"x": 3, "y": 4}},'
                      ' "labels": {"3": "L1"}}')
    monkeypatch.setattr(app, "STAGE_LAYOUT_FILE", layout)
    return workspace, reloads, groups, layout


def test_patch_moves_a_fixture_and_reloads(client, full_rig):
    workspace, reloads, _, _ = full_rig
    response = client.patch("/api/fixtures/3", json={"address": 1, "name": "Front"})
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert body["applied"] and body["fixture"]["address"] == 0 and body["fixture"]["name"] == "Front"
    assert reloads == [workspace.read_bytes()] == [(workspace.parent / "autostart.qxw").read_bytes()]


def test_patch_that_overlaps_changes_nothing(client, full_rig):
    workspace, reloads, _, _ = full_rig
    response = client.patch("/api/fixtures/3", json={"address": 21})
    assert response.status_code == 409 and "overlaps Back" in response.get_json()["error"]
    assert workspace.read_bytes() == RIG and reloads == []


def test_delete_clears_the_fixture_from_groups_and_the_stage(client, full_rig):
    import json
    workspace, reloads, groups, layout = full_rig
    response = client.delete("/api/fixtures/3")
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert body["applied"] and body["removed"]["scenes"] == 2 and body["removed"]["groups"] == 2
    assert [f["id"] for f in app.get_workspace_fixtures(ET.fromstring(workspace.read_bytes()))] == [4]
    assert json.loads(groups.read_text())["groups"]["Front"]["fixtures"] == [4]
    stored = json.loads(layout.read_text())
    assert stored["positions"] == {"4": {"x": 3, "y": 4}} and stored["labels"] == {}
    assert len(reloads) == 1


def test_delete_of_a_fixture_that_isnt_there_changes_nothing(client, full_rig):
    workspace, reloads, groups, _ = full_rig
    before = groups.read_text()
    response = client.delete("/api/fixtures/9")
    assert response.status_code == 404
    assert workspace.read_bytes() == RIG and reloads == [] and groups.read_text() == before
