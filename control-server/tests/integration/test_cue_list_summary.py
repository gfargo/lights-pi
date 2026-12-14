"""GET /api/cue_lists for the pickers: ?summary=1 drops the cue arrays, and
?colors=1 reads each look once per request, however many lists use it.

The test workspace has a dimmer on channel 1 and an RGB fixture on 2-4."""


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


def _palette_cue(at, name):
    return {"at": at, "action": "apply_palette", "parameters": {"palette": name}}


def _lists(client):
    _ok(client.post("/api/palettes", json={"name": "Red", "kind": "color", "values": {"2": 255}}))
    _ok(client.post("/api/palettes", json={"name": "Blue", "kind": "color", "values": {"4": 255}}))
    _ok(client.post("/api/cue_lists", json={"name": "Song A", "cues": [
        _palette_cue("0:00", "Red"), _palette_cue("0:01", "Blue")]}))
    _ok(client.post("/api/cue_lists", json={"name": "Song B", "cues": [
        _palette_cue("0:00", "Blue"), _palette_cue("0:02", "Red"), _palette_cue("0:03", "Red")]}))


def test_summary_leaves_out_the_cues_only(flask_client):
    client, _ = flask_client
    _lists(client)
    full = _ok(client.get("/api/cue_lists?colors=1"))["cue_lists"]
    summary = _ok(client.get("/api/cue_lists?colors=1&summary=1"))["cue_lists"]
    assert [len(cl["cues"]) for cl in full] == [2, 3]
    assert all("cues" not in cl for cl in summary)
    # The cues and their version (#416), which only means something with them.
    assert all("cues_version" not in cl for cl in summary)
    assert summary == [{k: v for k, v in cl.items() if k not in ("cues", "cues_version")} for cl in full]
    assert [cl["cue_count"] for cl in summary] == [2, 3]
    assert [cl["colors"] for cl in summary] == [["#ff0000", "#0000ff"], ["#0000ff", "#ff0000", "#ff0000"]]
    assert "colors" not in _ok(client.get("/api/cue_lists?summary=1"))["cue_lists"][0]


def test_colours_read_each_look_once_per_request(flask_client, monkeypatch):
    client, _ = flask_client
    import app as app_module
    _lists(client)
    read = []
    real = app_module._cue_colors
    monkeypatch.setattr(app_module, "_cue_colors", lambda cue, fixtures: read.append(cue) or real(cue, fixtures))
    _ok(client.get("/api/cue_lists?colors=1"))
    assert len(read) == 2                   # Red and Blue, shared by both lists
    _ok(client.get("/api/cue_lists?colors=1"))
    assert len(read) == 4                   # nothing is kept between requests: an edit shows at once
