"""Rehearsal markers API: /api/cue_lists/<id>/marks.

Markers are notes at a time on a cue list. They have their own store, so
the cues are never touched by them, and saving the cues never drops them.
"""
import json
import time


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


CUES = [{"at_ms": 0, "action": "blackout"}, {"at_ms": 4000, "action": "blackout"}]


def _make(client, name="Run-through"):
    return _ok(client.post("/api/cue_lists", json={"name": name, "cues": CUES}))["cue_list"]["id"]


def _cues(client, cl_id):
    return _ok(client.get(f"/api/cue_lists/{cl_id}"))["cue_list"]["cues"]


class TestMarksCrud:
    def test_round_trip(self, flask_client):
        client, _ = flask_client
        cl_id = _make(client)
        cues_before = _cues(client, cl_id)

        empty = _ok(client.get(f"/api/cue_lists/{cl_id}/marks"))
        assert empty["marks"] == [] and empty["summary"] == {"total": 0, "open": 0, "resolved": 0}

        a = _ok(client.post(f"/api/cue_lists/{cl_id}/marks", json={"at_ms": 61250, "note": "drop is late"}), 201)["mark"]
        b = _ok(client.post(f"/api/cue_lists/{cl_id}/marks", json={"at_ms": 2000}), 201)["mark"]
        assert a["at"] == "1:01.250" and a["note"] == "drop is late" and a["resolved"] is False
        assert b["note"] == ""

        got = _ok(client.get(f"/api/cue_lists/{cl_id}/marks"))
        assert [m["id"] for m in got["marks"]] == [b["id"], a["id"]]

        # Note typed later, then resolved
        upd = _ok(client.patch(f"/api/cue_lists/{cl_id}/marks/{b['id']}", json={"note": "too blue"}))["mark"]
        assert upd["note"] == "too blue"
        upd = _ok(client.patch(f"/api/cue_lists/{cl_id}/marks/{b['id']}", json={"resolved": True}))["mark"]
        assert upd["resolved"] is True
        assert _ok(client.get(f"/api/cue_lists/{cl_id}/marks"))["summary"] == {"total": 2, "open": 1, "resolved": 1}

        # Clear resolved, delete the other
        assert _ok(client.delete(f"/api/cue_lists/{cl_id}/marks/resolved"))["deleted"] == 1
        assert _ok(client.delete(f"/api/cue_lists/{cl_id}/marks/{a['id']}"))["deleted"] == a["id"]
        assert _ok(client.get(f"/api/cue_lists/{cl_id}/marks"))["marks"] == []

        assert _cues(client, cl_id) == cues_before

    def test_describe_carries_marks(self, flask_client):
        client, _ = flask_client
        cl_id = _make(client)
        _ok(client.post(f"/api/cue_lists/{cl_id}/marks", json={"at_ms": 1500, "note": "x"}), 201)
        cl = _ok(client.get(f"/api/cue_lists/{cl_id}"))["cue_list"]
        assert [m["note"] for m in cl["marks"]] == ["x"]
        assert len(cl["cues"]) == 2

    def test_by_name_and_per_list(self, flask_client):
        client, _ = flask_client
        one, two = _make(client, "One"), _make(client, "Two")
        _ok(client.post("/api/cue_lists/One/marks", json={"at_ms": 10}), 201)
        assert len(_ok(client.get(f"/api/cue_lists/{one}/marks"))["marks"]) == 1
        assert _ok(client.get(f"/api/cue_lists/{two}/marks"))["marks"] == []

    def test_errors(self, flask_client):
        client, _ = flask_client
        cl_id = _make(client)
        assert client.get("/api/cue_lists/999/marks").status_code == 404
        assert client.post("/api/cue_lists/999/marks", json={"at_ms": 1}).status_code == 404
        assert client.post(f"/api/cue_lists/{cl_id}/marks", json={"at_ms": -1}).status_code == 400
        assert client.post(f"/api/cue_lists/{cl_id}/marks", json={"at_ms": 1, "note": 5}).status_code == 400
        # Not running and no time given
        r = client.post(f"/api/cue_lists/{cl_id}/marks", json={})
        assert r.status_code == 400 and "isn't running" in r.get_json()["error"]
        assert client.patch(f"/api/cue_lists/{cl_id}/marks/42", json={"note": "x"}).status_code == 404
        assert client.delete(f"/api/cue_lists/{cl_id}/marks/42").status_code == 404
        mid = _ok(client.post(f"/api/cue_lists/{cl_id}/marks", json={"at_ms": 1}), 201)["mark"]["id"]
        assert client.patch(f"/api/cue_lists/{cl_id}/marks/{mid}", json={"resolved": "yes"}).status_code == 400


class TestMarksAndCues:
    def test_saving_cues_keeps_marks(self, flask_client):
        client, _ = flask_client
        cl_id = _make(client)
        _ok(client.post(f"/api/cue_lists/{cl_id}/marks", json={"at_ms": 3000, "note": "keep me"}), 201)
        _ok(client.patch(f"/api/cue_lists/{cl_id}", json={"cues": [{"at_ms": 0, "action": "blackout"}]}))
        assert [m["note"] for m in _ok(client.get(f"/api/cue_lists/{cl_id}/marks"))["marks"]] == ["keep me"]

    def test_marks_never_touch_the_cue_file(self, flask_client):
        client, _ = flask_client
        import app as app_module

        cl_id = _make(client)
        before = app_module.CUE_LISTS_FILE.read_text()
        mid = _ok(client.post(f"/api/cue_lists/{cl_id}/marks", json={"at_ms": 3000}), 201)["mark"]["id"]
        _ok(client.patch(f"/api/cue_lists/{cl_id}/marks/{mid}", json={"note": "n", "resolved": True}))
        _ok(client.delete(f"/api/cue_lists/{cl_id}/marks/{mid}"))
        assert app_module.CUE_LISTS_FILE.read_text() == before

    def test_deleting_the_list_drops_its_marks(self, flask_client):
        client, _ = flask_client
        import app as app_module

        keep, gone = _make(client, "Keep"), _make(client, "Gone")
        _ok(client.post(f"/api/cue_lists/{keep}/marks", json={"at_ms": 1}), 201)
        _ok(client.post(f"/api/cue_lists/{gone}/marks", json={"at_ms": 2}), 201)
        _ok(client.delete(f"/api/cue_lists/{gone}"))
        stored = json.loads(app_module.REHEARSAL_MARKS_FILE.read_text())
        assert list(stored["by_list"]) == [str(keep)]

    def test_without_at_ms_uses_the_playback_position(self, flask_client):
        client, _ = flask_client
        import app as app_module
        import cue_transport

        cl_id = _make(client)
        clock = cue_transport.new_clock(12_345, time.monotonic(), paused=True)
        app_module._active_cue_lists[cl_id] = {"clock": clock, "cues_fired": []}
        try:
            mark = _ok(client.post(f"/api/cue_lists/{cl_id}/marks", json={"note": "here"}), 201)["mark"]
        finally:
            app_module._active_cue_lists.pop(cl_id, None)
        assert mark["at_ms"] == 12_345


def test_corrupt_store_is_quarantined(flask_client):
    client, _ = flask_client
    import app as app_module

    cl_id = _make(client)
    app_module.REHEARSAL_MARKS_FILE.write_text("{not json")
    assert _ok(client.get(f"/api/cue_lists/{cl_id}/marks"))["marks"] == []
    _ok(client.post(f"/api/cue_lists/{cl_id}/marks", json={"at_ms": 5}), 201)
    assert len(_ok(client.get(f"/api/cue_lists/{cl_id}/marks"))["marks"]) == 1
