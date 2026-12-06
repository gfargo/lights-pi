"""/api/grand_master: sets QLC+'s grand master and reads it back."""
import json

import pytest


@pytest.fixture
def gm_client(flask_client, monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, "_grand_master_level", 255)
    return flask_client, app_module


def test_grand_master_round_trip(gm_client):
    (client, recorded), app_module = gm_client
    assert client.get("/api/grand_master").get_json()["value"] == 255
    r = client.post("/api/grand_master", json={"percent": 40})
    body = r.get_json()
    assert r.status_code == 200 and body["value"] == 102 and body["percent"] == 40
    assert recorded == ["GM_VALUE|102"]
    # Survives a reload: read back from the server and from the file.
    assert client.get("/api/grand_master").get_json()["value"] == 102
    assert json.loads(app_module.GRAND_MASTER_FILE.read_text()) == {"value": 102}
    assert app_module._load_grand_master() == 102


def test_grand_master_rejects_bad_body(gm_client):
    (client, recorded), _ = gm_client
    r = client.post("/api/grand_master", json={"value": "loud"})
    assert r.status_code == 400 and recorded == []


def test_fixtures_in_stage_order(flask_client):
    client, _ = flask_client
    default = [f["id"] for f in client.get("/api/fixtures").get_json()["fixtures"]]
    assert default == [1, 2]
    client.post("/api/stage_layout", json={"room": {"width": 8, "height": 5},
                                          "positions": {"2": {"x": 1, "y": 1}, "1": {"x": 6, "y": 1}}})
    staged = [f["id"] for f in client.get("/api/fixtures?order=stage").get_json()["fixtures"]]
    assert staged == [2, 1]
    # The plain list keeps workspace order for everything else.
    assert [f["id"] for f in client.get("/api/fixtures").get_json()["fixtures"]] == [1, 2]


def test_stage_labels_round_trip_and_reach_fixture_lists(flask_client):
    client, _ = flask_client
    client.post("/api/stage_layout", json={"positions": {"2": {"x": 1, "y": 1}, "1": {"x": 6, "y": 1}},
                                          "labels": {"2": " L1 ", "1": "L2", "9": ""}})
    layout = client.get("/api/stage_layout").get_json()
    assert layout["labels"] == {"2": "L1", "1": "L2"}
    staged = client.get("/api/fixtures?order=stage").get_json()["fixtures"]
    assert [(f["id"], f["stage_label"]) for f in staged] == [(2, "L1"), (1, "L2")]
    # Labels ride along on the id-ordered list too; names stay QLC+'s own.
    plain = client.get("/api/fixtures").get_json()["fixtures"]
    assert [(f["id"], f["stage_label"]) for f in plain] == [(1, "L2"), (2, "L1")]
    assert all(not f["name"].startswith("L") for f in plain)
    colours = client.get("/api/stage/colors").get_json()["fixtures"]
    assert [(f["id"], f["stage_label"]) for f in colours] == [(2, "L1"), (1, "L2")]
    # A save without "labels" (an older client) keeps them.
    client.post("/api/stage_layout", json={"positions": {"2": {"x": 7, "y": 1}, "1": {"x": 6, "y": 1}}})
    assert client.get("/api/stage_layout").get_json()["labels"] == {"2": "L1", "1": "L2"}
    assert [f["id"] for f in client.get("/api/stage/colors").get_json()["fixtures"]] == [1, 2]
    # Sending empty labels clears them.
    client.post("/api/stage_layout", json={"labels": {}})
    assert client.get("/api/stage_layout").get_json()["labels"] == {}


def _channels(fixture):
    # Test Dimmer: dimmer + RGB; Test RGB: colour only.
    if fixture["name"] == "Test Dimmer":
        return [{"offset": 0, "role": "dimmer"}, {"offset": 1, "role": "red"},
                {"offset": 2, "role": "green"}, {"offset": 3, "role": "blue"}]
    return [{"offset": 0, "role": "red"}, {"offset": 1, "role": "green"}, {"offset": 2, "role": "blue"}]


def test_even_master_marks_colour_on_dimmer_fixtures_only(gm_client, monkeypatch):
    import xml.etree.ElementTree as ET
    (client, _), app_module = gm_client
    monkeypatch.setattr(app_module, "_fixture_channels_info", _channels)
    assert app_module._ensure_even_master() == 1
    ns = "{http://www.qlcplus.org/Workspace}"
    root = ET.parse(app_module.WORKSPACE_PATH).getroot()
    ltp = {f.find(f"{ns}Name").text: (f.find(f"{ns}ForcedLTP").text if f.find(f"{ns}ForcedLTP") is not None else None)
           for f in root.iter(f"{ns}Fixture")}
    assert ltp == {"Test Dimmer": "1,2,3", "Test RGB": None}
    # Idempotent, and the workspace still loads.
    assert app_module._ensure_even_master() == 0
    assert [f["id"] for f in app_module.get_workspace_fixtures()] == [1, 2]
    restarts = []
    monkeypatch.setattr(app_module, "IS_LOCAL", True)
    monkeypatch.setattr(app_module, "MOCK_DMX", False)
    monkeypatch.setattr(app_module, "_restart_qlc", lambda: restarts.append(1) or {"success": True})
    body = client.post("/api/grand_master/apply").get_json()
    assert body == {"success": True, "marked": 0, "restarted": True} and restarts == [1]
