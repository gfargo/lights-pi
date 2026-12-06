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
