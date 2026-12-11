"""GET /api/cue_lists/<id>?known_version=: Show mode polls a running timed
list twice a second, and gets its cues only when they changed. The clock,
rehearsal marks and song details come every time."""
import pytest


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


class _Handle:
    def __init__(self, coro):
        self.coro = coro

    def cancel(self):
        self.coro.close()


CUES = [{"at": "0:00", "action": "blackout"}, {"at": "0:30", "action": "blackout"}]


@pytest.fixture
def listed(flask_client, monkeypatch):
    client, _ = flask_client
    import app as app_module
    monkeypatch.setattr(app_module, "_active_cue_lists", {})
    cl_id = _ok(client.post("/api/cue_lists", json={"name": "Song", "cues": CUES}))["cue_list"]["id"]
    return client, app_module, cl_id


def _get(client, cl_id, known=None):
    url = f"/api/cue_lists/{cl_id}" + (f"?known_version={known}" if known is not None else "")
    return _ok(client.get(url))["cue_list"]


def test_full_answer_carries_a_version(listed):
    client, _, cl_id = listed
    full = _get(client, cl_id)
    assert len(full["cues"]) == 2 and "cues_unchanged" not in full
    assert isinstance(full["version"], str) and full["version"]
    assert _get(client, cl_id)["version"] == full["version"]       # stable while nothing changes


def test_known_version_leaves_out_the_cues_but_not_the_rest(listed):
    client, _, cl_id = listed
    full = _get(client, cl_id)
    _ok(client.post(f"/api/cue_lists/{cl_id}/marks", json={"at_ms": 1500, "note": "late"}), 201)
    light = _get(client, cl_id, full["version"])
    assert "cues" not in light and light["cues_unchanged"] is True
    assert light["version"] == full["version"]
    assert light["runtime"] == {"running": False}
    assert [m["note"] for m in light["marks"]] == ["late"]           # marks aren't part of the version
    assert light["audio"] == full["audio"]
    for key in ("id", "name", "duration_ms", "cue_count", "audio_offset_ms"):
        assert light[key] == full[key], key


def test_a_stale_or_unknown_version_gets_the_cues(listed):
    client, _, cl_id = listed
    for known in ("", "nope", "0" * 16):
        assert len(_get(client, cl_id, known)["cues"]) == 2


@pytest.mark.parametrize("patch", [
    {"cues": [{"at": "0:00", "action": "blackout"}, {"at": "0:45", "action": "blackout"}]},
    {"name": "Song (encore)"},
    {"description": "second half"},
    {"audio_offset_ms": 2000},
])
def test_any_change_to_the_list_changes_the_version(listed, patch):
    client, _, cl_id = listed
    before = _get(client, cl_id)["version"]
    _ok(client.patch(f"/api/cue_lists/{cl_id}", json=patch))
    after = _get(client, cl_id, before)
    assert after["version"] != before
    assert "cues" in after and "cues_unchanged" not in after


def test_versions_differ_between_lists_with_the_same_cues(listed):
    client, _, cl_id = listed
    other = _ok(client.post("/api/cue_lists", json={"name": "Song 2", "cues": CUES}))["cue_list"]["id"]
    assert _get(client, cl_id)["version"] != _get(client, other)["version"]


def test_running_list_reports_its_clock_without_cues(listed, monkeypatch):
    client, app_module, cl_id = listed
    monkeypatch.setattr(app_module, "_qlc_submit", lambda coro: _Handle(coro))
    version = _get(client, cl_id)["version"]
    _ok(client.post(f"/api/cue_lists/{cl_id}/go", json={"at_ms": 10_000}))
    light = _get(client, cl_id, version)
    assert "cues" not in light
    assert light["runtime"]["running"] is True and light["runtime"]["elapsed_ms"] >= 10_000
    app_module._stop_cue_list(cl_id)


def test_unknown_list_is_still_a_404(listed):
    client, _, _ = listed
    assert client.get("/api/cue_lists/999?known_version=abc").status_code == 404
