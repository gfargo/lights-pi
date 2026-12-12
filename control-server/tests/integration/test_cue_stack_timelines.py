"""Cue stack cues that run a whole timeline: a show as a running order of
songs. GO starts the next song's timeline from the top (its timing, effects
and music intact), the next GO, Back or Release stops it, and a follow time
counts from the end of the timeline.

Tasks bound for the QLC+ loop (the timeline runner, the stack's watch on it)
are captured, not run, so each test drives the clock it needs.
"""
import asyncio
import json
import time

import pytest


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


class _Handle:
    def __init__(self, coro):
        self.coro = coro

    def cancel(self):
        return True


@pytest.fixture
def rig(flask_client, monkeypatch):
    client, _recorded = flask_client
    import app as app_module

    handles: list[_Handle] = []

    def submit(coro):
        handles.append(_Handle(coro))
        return handles[-1]

    monkeypatch.setattr(app_module, "_qlc_submit", submit)
    monkeypatch.setattr(app_module, "_active_cue_lists", {})
    monkeypatch.setattr(app_module, "_fx_running", {})
    monkeypatch.setattr(app_module, "_fx_base", {})
    monkeypatch.setattr(app_module, "_fx_task", None)
    monkeypatch.setattr(app_module, "_stack_task", None)
    monkeypatch.setattr(app_module, "_stack_rt", {
        "stack_id": None, "index": None, "cue_id": None, "run": 0,
        "fade": None, "following": False, "levels": {}, "overridden": set(), "blackout": False,
        "timeline": None,
    })
    monkeypatch.setattr(app_module, "_show_resume", {"plan": None, "handled": True, "state": None, "result": None})
    monkeypatch.setattr(app_module, "_show_state_written", None)
    yield client, app_module, handles
    for h in handles:
        h.coro.close()


def _timeline(client, name, last_at="0:03"):
    body = _ok(client.post("/api/cue_lists", json={"name": name, "cues": [
        {"at": "0:00", "action": "blackout"}, {"at": last_at, "action": "blackout"}]}))
    return body.get("cue_list") or body


def _watches(app_module, handles):
    """The stack's end-of-timeline watches captured so far."""
    return [h for h in handles if h.coro.cr_code is app_module._run_cue_stack_timeline_async.__code__]


def _run(handle):
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(handle.coro)
    finally:
        loop.close()


def _show(client, app_module, follow=None):
    a = _timeline(client, "SW Review 1 Bedroom Scene")
    b = _timeline(client, "SW Review 2 Hallway", last_at="0:05")
    c = _timeline(client, "SW Review 3 Street")
    stack = _ok(client.post("/api/cue_stacks", json={"name": "Shadow World", "cues": [
        {"number": 1, "cue_list": a["name"], "follow": follow},
        {"number": 2, "look": {"cue_list": str(b["id"])}, "follow": follow},
        {"number": 3, "timeline": "sw review 3 street"},
    ]}))["cue_stack"]
    return stack, a, b, c


class TestSongVersion:
    def test_a_timeline_cue_says_which_song_the_pi_holds(self, rig, monkeypatch, tmp_path):
        """Show mode downloads each timeline's song ahead, by this version."""
        client, app_module, _ = rig
        monkeypatch.setattr(app_module, "CUE_AUDIO_DIR", tmp_path)
        stack, a, b, _c = _show(client, app_module)
        data = app_module._load_cue_lists()
        for cl in data["cue_lists"]:
            if cl["id"] == a["id"]:
                cl["audio_file"] = "bedroom.mp3"       # placed on the Pi
            elif cl["id"] == b["id"]:
                cl["audio_file"] = "hallway.mp3"       # named, but no file
        app_module._save_cue_lists(data)
        (tmp_path / "bedroom.mp3").write_bytes(b"ID3" + b"\0" * 64)

        cues = _ok(client.get(f"/api/cue_stacks/{stack['id']}"))["cue_stack"]["cues"]
        first, second, third = (c["timeline"] for c in cues)
        assert first["audio_version"] and first["song"] is True
        assert second["audio_version"] is None and second["song"] is True
        assert third["audio_version"] is None and third["song"] is False

        (tmp_path / "bedroom.mp3").write_bytes(b"ID3" + b"\0" * 128)     # replaced
        again = _ok(client.get(f"/api/cue_stacks/{stack['id']}"))["cue_stack"]["cues"][0]["timeline"]
        assert again["audio_version"] != first["audio_version"]

    def test_a_timeline_cue_says_whether_the_pi_holds_its_waveform(self, rig, monkeypatch, tmp_path):
        """Show mode fetches only stored peaks, never a WAV decode."""
        client, app_module, _ = rig
        monkeypatch.setattr(app_module, "CUE_AUDIO_DIR", tmp_path)
        monkeypatch.setattr(app_module, "_waveform_meta_cache", {})
        stack, a, b, _c = _show(client, app_module)
        data = app_module._load_cue_lists()
        for cl in data["cue_lists"]:
            if cl["id"] in (a["id"], b["id"]):
                cl["audio_file"] = "song.mp3"
        app_module._save_cue_lists(data)
        app_module._waveform_sidecar_path(a["id"]).write_text(json.dumps({
            "audio_file": "song.mp3", "resolution_ms": 50, "audio_duration_ms": 100,
            "peaks": [[0.5, 0.2], [0.4, 0.1]]}))

        cues = _ok(client.get(f"/api/cue_stacks/{stack['id']}"))["cue_stack"]["cues"]
        assert [c["timeline"]["waveform"] for c in cues] == [True, False, False]


class TestCreate:
    def test_timelines_are_stored_by_id_and_labelled(self, rig):
        client, app_module, _ = rig
        stack, a, b, c = _show(client, app_module)
        cues = stack["cues"]
        assert [x["look"] for x in cues] == [{"cue_list": str(a["id"])}, {"cue_list": str(b["id"])},
                                            {"cue_list": str(c["id"])}]
        assert [x["label"] for x in cues] == [a["name"], b["name"], c["name"]]
        assert cues[0]["look_label"] == f"Timeline: {a['name']}"
        assert all(x["fade_ms"] == 0 and x["delay_ms"] == 0 for x in cues)

        # Renaming a timeline keeps the cue.
        _ok(client.patch(f"/api/cue_lists/{a['id']}", json={"name": "Bedroom"}))
        again = _ok(client.get(f"/api/cue_stacks/{stack['id']}"))["cue_stack"]
        assert again["cues"][0]["look_label"] == "Timeline: Bedroom"

    def test_a_missing_timeline_is_refused(self, rig):
        client, *_ = rig
        body = _ok(client.post("/api/cue_stacks", json={"name": "Bad", "cues": [
            {"number": 1, "cue_list": "No such song"}]}), status=400)
        assert "timeline not found" in body["error"]

    def test_mixed_with_looks(self, rig):
        client, *_ = rig
        a = _timeline(client, "Song")
        stack = _ok(client.post("/api/cue_stacks", json={"name": "Mixed", "cues": [
            {"number": 1, "look": {"values": {"1": 255}}, "fade": "2s"},
            {"number": 2, "cue_list": a["id"], "fade": "5s", "delay": "1s"}]}))["cue_stack"]
        assert stack["cues"][0]["fade_ms"] == 2000
        assert stack["cues"][1]["fade_ms"] == 0 and stack["cues"][1]["delay_ms"] == 0


class TestGo:
    def test_go_runs_each_timeline_and_the_next_go_stops_the_last(self, rig):
        client, app_module, handles = rig
        stack, a, b, _c = _show(client, app_module)

        state = _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={}))["state"]
        assert state["current"]["number"] == 1
        assert state["timeline"]["cue_list_id"] == a["id"] and state["timeline"]["running"] is True
        assert state["timeline"]["duration_ms"] == 3000
        assert list(app_module._active_cue_lists) == [a["id"]]
        first = app_module._active_cue_lists[a["id"]]
        assert len(_watches(app_module, handles)) == 1

        state = _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={}))["state"]
        assert state["current"]["number"] == 2
        assert state["timeline"]["cue_list_id"] == b["id"] and state["timeline"]["duration_ms"] == 5000
        assert list(app_module._active_cue_lists) == [b["id"]]
        assert first["stopped"] is True

        # Back runs the previous song again, from the top.
        state = _ok(client.post(f"/api/cue_stacks/{stack['id']}/back", json={}))["state"]
        assert state["current"]["number"] == 1 and list(app_module._active_cue_lists) == [a["id"]]
        assert app_module._active_cue_lists[a["id"]] is not first

    def test_release_stops_the_timeline(self, rig):
        client, app_module, _ = rig
        stack, a, *_ = _show(client, app_module)
        _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={}))
        entry = app_module._active_cue_lists[a["id"]]
        state = _ok(client.post(f"/api/cue_stacks/{stack['id']}/release", json={}))["state"]
        assert state["active"] is False and state["timeline"] is None
        assert app_module._active_cue_lists == {} and entry["stopped"] is True

    def test_a_look_cue_after_a_timeline_stops_it_and_its_effects(self, rig, monkeypatch):
        client, app_module, _ = rig
        _ok(client.post("/api/effects", json={"name": "Wave", "type": "dimmer_wave", "fixtures": [1]}))
        _ok(client.post("/api/effects", json={"name": "Other", "type": "dimmer_wave", "fixtures": [1]}))
        song = _ok(client.post("/api/cue_lists", json={"name": "Song", "cues": [
            {"at": "0:00", "action": "start_effect", "parameters": {"effect": "Wave"}},
            {"at": "0:04", "action": "blackout"}]}))
        song = song.get("cue_list") or song
        stack = _ok(client.post("/api/cue_stacks", json={"name": "S", "cues": [
            {"number": 1, "cue_list": song["id"]},
            {"number": 2, "look": {"values": {"1": 255}}}]}))["cue_stack"]
        _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={}))
        # The runner is captured, so start the effects as the song (and the operator) would.
        _ok(client.post("/api/effects/wave/start"))
        _ok(client.post("/api/effects/other/start"))
        _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={}))
        names = sorted(r["effect"]["name"] for r in app_module._fx_running.values())
        assert names == ["Other"]          # the song's effect stopped, the other one stays
        assert app_module._active_cue_lists == {}

    def test_a_missing_timeline_at_go(self, rig):
        client, app_module, _ = rig
        stack, a, *_ = _show(client, app_module)
        _ok(client.delete(f"/api/cue_lists/{a['id']}"))
        body = _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={}), status=404)
        assert "Missing timeline" in body["error"]


class TestFollow:
    def test_follow_counts_from_the_end_of_the_timeline(self, rig):
        client, app_module, handles = rig
        import cue_transport
        stack, a, b, _c = _show(client, app_module, follow=0)
        _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={}))
        entry = app_module._active_cue_lists[a["id"]]
        # The song has played to its end.
        entry["clock"] = cue_transport.new_clock(3000, time.monotonic())
        _run(_watches(app_module, handles)[-1])
        state = _ok(client.get("/api/cue_stacks/active"))
        assert state["current"]["number"] == 2
        assert state["timeline"]["cue_list_id"] == b["id"]

    def test_no_follow_waits_for_go(self, rig):
        client, app_module, handles = rig
        import cue_transport
        stack, a, *_ = _show(client, app_module)
        _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={}))
        app_module._active_cue_lists[a["id"]]["clock"] = cue_transport.new_clock(3500, time.monotonic())
        _run(_watches(app_module, handles)[-1])
        state = _ok(client.get("/api/cue_stacks/active"))
        assert state["current"]["number"] == 1
        assert state["timeline"]["ended"] is True and state["timeline"]["elapsed_ms"] == 3000

    def test_a_hand_stop_cancels_the_follow(self, rig):
        client, app_module, handles = rig
        stack, a, *_ = _show(client, app_module, follow=0)
        _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={}))
        _ok(client.post(f"/api/cue_lists/{a['id']}/stop", json={}))
        _run(_watches(app_module, handles)[-1])
        state = _ok(client.get("/api/cue_stacks/active"))
        assert state["current"]["number"] == 1 and state["timeline"]["stopped"] is True

    def test_the_song_length_counts_when_longer(self, rig, monkeypatch):
        client, app_module, _ = rig
        stack, a, *_ = _show(client, app_module)
        monkeypatch.setattr(app_module, "_waveform_duration_ms",
                            lambda cl_id: 200000 if cl_id == a["id"] else None)
        data = app_module._load_cue_lists()
        next(cl for cl in data["cue_lists"] if cl["id"] == a["id"])["audio_file"] = "song.mp3"
        app_module._save_cue_lists(data)
        state = _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={}))["state"]
        assert state["timeline"]["duration_ms"] == 200000


class TestBlackoutAndResume:
    def test_blackout_pauses_and_go_on_the_cue_carries_on(self, rig):
        client, app_module, handles = rig
        stack, a, *_ = _show(client, app_module, follow=0)
        state = _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={}))["state"]
        entry = app_module._active_cue_lists[a["id"]]
        _ok(client.post("/api/blackout", json={}))
        assert entry["clock"]["paused"] is True
        state = _ok(client.get("/api/cue_stacks/active"))
        assert state["timeline"]["paused"] is True and state["blackout"] is True

        watches = len(_watches(app_module, handles))
        state = _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={"cue": state["current"]["id"]}))["state"]
        assert app_module._active_cue_lists[a["id"]] is entry          # the same run, not a restart
        assert entry["clock"]["paused"] is False and state["timeline"]["paused"] is False
        assert len(_watches(app_module, handles)) == watches + 1

    def test_resume_after_a_restart_picks_the_timeline_back_up(self, rig):
        client, app_module, _ = rig
        stack, a, *_ = _show(client, app_module, follow=0)
        _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={}))
        _ok(client.post(f"/api/cue_lists/{a['id']}/seek", json={"at": "0:02"}))
        assert app_module._save_show_state_if_changed() is True
        saved = json.loads(app_module.SHOW_STATE_FILE.read_text())
        assert saved["stack"]["cue_id"] == stack["cues"][0]["id"]

        # A fresh process.
        app_module._stack_rt.update(stack_id=None, index=None, cue_id=None, blackout=False, timeline=None)
        app_module._active_cue_lists.clear()
        app_module._show_resume_init()
        state = _ok(client.get("/api/cue_stacks/active"))
        assert state["current"]["number"] == 1 and state["timeline"] is None

        _ok(client.post("/api/show/resume", json={}))
        state = _ok(client.get("/api/cue_stacks/active"))
        assert state["timeline"]["cue_list_id"] == a["id"] and state["timeline"]["paused"] is True
        assert 2000 <= state["timeline"]["elapsed_ms"] < 3000
        entry = app_module._active_cue_lists[a["id"]]
        _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={"cue": state["current"]["id"]}))
        assert app_module._active_cue_lists[a["id"]] is entry and entry["clock"]["paused"] is False


class TestLooksExpansion:
    def test_stack_cues_of_a_timeline(self, rig):
        client, *_ = rig
        a = _timeline(client, "Song")
        body = _ok(client.get(f"/api/cue_lists/{a['id']}/stack_cues"))
        assert body["cues"] == [] and len(body["left_out"]) == 2
        assert client.get("/api/cue_lists/999/stack_cues").status_code == 404
