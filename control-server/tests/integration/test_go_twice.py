"""A GO whose answer is lost gets pressed again. The second press must not
move a second cue or start a running timeline (and its song) again from the
top; and a timeline or stack is found by its id before anyone's name."""
import time

import app as app_module
import cue_transport
import pytest

from .test_cue_stack_timelines import _ok, _show, _timeline, rig  # noqa: F401  (rig is a fixture)


class TestIdThenName:
    ITEMS = [{"id": 1, "name": "2"}, {"id": 2, "name": "1"}, {"id": 3, "name": "Finale"}]

    @pytest.mark.parametrize("ref,want", [(2, 2), ("2", 2), (" 1 ", 1), ("finale", 3), ("FINALE", 3), ("9", None), ("", None)])
    def test_the_id_wins_over_a_name_that_looks_like_one(self, ref, want):
        found = app_module.id_then_name(self.ITEMS, ref)
        assert (found and found["id"]) == want

    def test_a_name_still_finds_it_when_no_id_matches(self):
        assert app_module.id_then_name([{"id": 1, "name": "7"}], "7")["id"] == 1

    def test_routes_open_the_one_asked_for_by_id(self, rig):  # noqa: F811
        client, _app, _ = rig
        first = _timeline(client, "2")
        second = _timeline(client, "1")
        assert (first["id"], second["id"]) == (1, 2)
        assert _ok(client.get("/api/cue_lists/2"))["cue_list"]["name"] == "1"
        assert _ok(client.get("/api/cue_lists/1"))["cue_list"]["name"] == "2"


class TestFromMismatch:
    @pytest.mark.parametrize("sent,current,refused", [
        (app_module.STACK_FROM_ANY, 5, False), (app_module.STACK_FROM_ANY, None, False),
        (5, 5, False), ("5", 5, False), (None, None, False),
        (4, 5, True), (None, 5, True), (5, None, True),
    ])
    def test_rule(self, sent, current, refused):
        assert app_module.stack_from_mismatch(sent, current) is refused


class TestStackGoTwice:
    def test_the_same_go_arriving_twice_moves_one_cue(self, rig):  # noqa: F811
        client, app_module, _ = rig
        stack, *_ = _show(client, app_module)
        sid = stack["id"]
        first = _ok(client.post(f"/api/cue_stacks/{sid}/go", json={"from": None}))["state"]
        assert first["current"]["number"] == 1
        again = client.post(f"/api/cue_stacks/{sid}/go", json={"from": None})      # the same press, sent again
        assert again.status_code == 409
        body = again.get_json()
        assert body["state"]["current"]["number"] == 1 and "moved on" in body["error"]
        assert body["state"]["fired"] == first["fired"]
        nxt = _ok(client.post(f"/api/cue_stacks/{sid}/go", json={"from": first["current"]["id"]}))["state"]
        assert nxt["current"]["number"] == 2

    def test_back_twice_goes_back_once(self, rig):  # noqa: F811
        client, app_module, _ = rig
        sid = _show(client, app_module)[0]["id"]
        for _ in range(3):
            state = _ok(client.post(f"/api/cue_stacks/{sid}/go"))["state"]
        on3 = state["current"]["id"]
        assert _ok(client.post(f"/api/cue_stacks/{sid}/back", json={"from": on3}))["state"]["current"]["number"] == 2
        assert client.post(f"/api/cue_stacks/{sid}/back", json={"from": on3}).status_code == 409
        assert _ok(client.get("/api/cue_stacks/active"))["current"]["number"] == 2

    def test_callers_that_say_nothing_step_as_before(self, rig):  # noqa: F811
        """OSC, MIDI, the editor and agents send no "from"."""
        client, app_module, _ = rig
        sid = _show(client, app_module)[0]["id"]
        assert _ok(client.post(f"/api/cue_stacks/{sid}/go"))["state"]["current"]["number"] == 1
        assert _ok(client.post(f"/api/cue_stacks/{sid}/go", json={}))["state"]["current"]["number"] == 2
        assert _ok(client.post(f"/api/cue_stacks/{sid}/back"))["state"]["current"]["number"] == 1

    def test_a_resume_sent_twice_does_not_restart_the_timeline(self, rig):  # noqa: F811
        client, app_module, _ = rig
        stack, a, *_ = _show(client, app_module)
        sid = stack["id"]
        cue = _ok(client.post(f"/api/cue_stacks/{sid}/go"))["state"]["current"]
        entry = app_module._active_cue_lists[a["id"]]
        _ok(client.post("/api/blackout", json={}))                       # pauses the timeline
        assert entry["clock"]["paused"] is True
        _ok(client.post(f"/api/cue_stacks/{sid}/go", json={"cue": cue["id"], "resume": True}))
        assert entry["clock"]["paused"] is False
        fired = _ok(client.get("/api/cue_stacks/active"))["fired"]
        state = _ok(client.post(f"/api/cue_stacks/{sid}/go", json={"cue": cue["id"], "resume": True}))["state"]
        assert app_module._active_cue_lists[a["id"]] is entry              # the same run, not a new one
        assert state["fired"] == fired and state["timeline"]["paused"] is False

    def test_a_jump_to_the_running_cue_without_resume_still_restarts_it(self, rig):  # noqa: F811
        """The editor's "Go to" on the current cue: as before."""
        client, app_module, _ = rig
        stack, a, *_ = _show(client, app_module)
        cue = _ok(client.post(f"/api/cue_stacks/{stack['id']}/go"))["state"]["current"]
        entry = app_module._active_cue_lists[a["id"]]
        _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={"cue": cue["id"]}))
        assert app_module._active_cue_lists[a["id"]] is not entry


class TestListGoTwice:
    def test_if_stopped_starts_once(self, rig):  # noqa: F811
        client, app_module, _ = rig
        cl = _timeline(client, "Overture")
        _ok(client.post(f"/api/cue_lists/{cl['id']}/go", json={"if_stopped": True}))
        entry = app_module._active_cue_lists[cl["id"]]
        again = client.post(f"/api/cue_lists/{cl['id']}/go", json={"if_stopped": True})
        body = again.get_json()
        assert again.status_code == 409 and body["already_running"] is True and body["runtime"]["running"] is True
        assert app_module._active_cue_lists[cl["id"]] is entry

    def test_a_plain_go_still_restarts(self, rig):  # noqa: F811
        client, app_module, _ = rig
        cl = _timeline(client, "Overture")
        _ok(client.post(f"/api/cue_lists/{cl['id']}/go"))
        entry = app_module._active_cue_lists[cl["id"]]
        _ok(client.post(f"/api/cue_lists/{cl['id']}/go", json={"if_stopped": False}))
        assert app_module._active_cue_lists[cl["id"]] is not entry


class TestResumeFromAStalePage:
    def test_resume_on_a_page_that_is_behind_does_not_jump_back(self, rig):  # noqa: F811
        """A second screen still shows cue 1 paused; the booth has moved to cue 2."""
        client, app_module, _ = rig
        stack, a, b, _c = _show(client, app_module)
        sid = stack["id"]
        first = _ok(client.post(f"/api/cue_stacks/{sid}/go"))["state"]["current"]
        _ok(client.post(f"/api/cue_stacks/{sid}/go"))                       # the booth: cue 2
        running = app_module._active_cue_lists[b["id"]]
        for body in ({"cue": first["id"], "resume": True, "from": first["id"]},     # RESUME
                     {"cue": first["id"], "from": first["id"]}):                    # Restore
            r = client.post(f"/api/cue_stacks/{sid}/go", json=body)
            assert r.status_code == 409 and r.get_json()["state"]["current"]["number"] == 2
        assert app_module._active_cue_lists[b["id"]] is running
        assert a["id"] not in app_module._active_cue_lists

    def test_resume_of_a_timeline_stopped_while_paused_does_not_restart_it(self, rig):  # noqa: F811
        client, app_module, _ = rig
        stack, a, *_ = _show(client, app_module)
        sid = stack["id"]
        cue = _ok(client.post(f"/api/cue_stacks/{sid}/go"))["state"]["current"]
        _ok(client.post("/api/blackout", json={}))
        _ok(client.post(f"/api/cue_lists/{a['id']}/stop"))                  # stopped from the editor, say
        r = client.post(f"/api/cue_stacks/{sid}/go", json={"cue": cue["id"], "resume": True, "from": cue["id"]})
        assert r.status_code == 409 and "stopped" in r.get_json()["error"]
        assert a["id"] not in app_module._active_cue_lists

    def test_restore_on_the_current_cue_still_carries_on(self, rig):  # noqa: F811
        client, app_module, _ = rig
        stack, a, *_ = _show(client, app_module)
        sid = stack["id"]
        cue = _ok(client.post(f"/api/cue_stacks/{sid}/go"))["state"]["current"]
        entry = app_module._active_cue_lists[a["id"]]
        _ok(client.post("/api/blackout", json={}))
        state = _ok(client.post(f"/api/cue_stacks/{sid}/go", json={"cue": cue["id"], "from": cue["id"]}))["state"]
        assert app_module._active_cue_lists[a["id"]] is entry and entry["clock"]["paused"] is False
        assert state["blackout"] is False


def _played_out(app_module, cl_id, *, still_listed=False):
    """Cue 1's timeline (3 s long) has reached its end: its clock is past
    it, and the engine has dropped it, unless *still_listed* (its last tick)."""
    entry = app_module._active_cue_lists[cl_id]
    entry["clock"] = cue_transport.new_clock(60_000, time.monotonic())
    if not still_listed:
        app_module._active_cue_lists.pop(cl_id)
    return entry


class TestRestoreAfterTheSongEnded:
    """#423: Blackout after a song has ended, then Restore, started the song
    again from 0:00. Restore now never restarts a timeline; GO goes on."""

    @pytest.mark.parametrize("body", [{"resume": True}, {}], ids=["restore", "restore-from-an-old-page"])
    def test_restore_does_not_start_the_song_again(self, rig, body):  # noqa: F811
        client, app_module, _ = rig
        stack, a, *_ = _show(client, app_module)
        sid = stack["id"]
        cue = _ok(client.post(f"/api/cue_stacks/{sid}/go"))["state"]["current"]
        _played_out(app_module, a["id"])
        _ok(client.post("/api/blackout", json={}))
        fired = _ok(client.get("/api/cue_stacks/active"))["fired"]
        r = client.post(f"/api/cue_stacks/{sid}/go", json={"cue": cue["id"], "from": cue["id"], **body})
        assert r.status_code == 409 and "played to its end" in r.get_json()["error"]
        state = r.get_json()["state"]
        assert state["fired"] == fired and state["blackout"] is True
        assert a["id"] not in app_module._active_cue_lists
        # GO goes on to the next cue.
        state = _ok(client.post(f"/api/cue_stacks/{sid}/go", json={"from": cue["id"]}))["state"]
        assert state["current"]["number"] == 2 and state["blackout"] is False

    def test_restore_in_the_last_tick_does_not_carry_on_past_the_end(self, rig):  # noqa: F811
        """The engine hasn't dropped it yet: carrying on would fire the cue's follow at once."""
        client, app_module, _ = rig
        stack, a, *_ = _show(client, app_module, follow="0")
        sid = stack["id"]
        cue = _ok(client.post(f"/api/cue_stacks/{sid}/go"))["state"]["current"]
        entry = _played_out(app_module, a["id"], still_listed=True)
        _ok(client.post("/api/blackout", json={}))                  # pauses it, past its end
        r = client.post(f"/api/cue_stacks/{sid}/go", json={"cue": cue["id"], "resume": True, "from": cue["id"]})
        assert r.status_code == 409 and "played to its end" in r.get_json()["error"]
        assert app_module._active_cue_lists[a["id"]] is entry and entry["clock"]["paused"] is True

    def test_the_editors_go_to_still_starts_it_again(self, rig):  # noqa: F811
        """No "from": the editor or an agent going to the cue on purpose."""
        client, app_module, _ = rig
        stack, a, *_ = _show(client, app_module)
        cue = _ok(client.post(f"/api/cue_stacks/{stack['id']}/go"))["state"]["current"]
        entry = _played_out(app_module, a["id"])
        state = _ok(client.post(f"/api/cue_stacks/{stack['id']}/go", json={"cue": cue["id"]}))["state"]
        assert app_module._active_cue_lists[a["id"]] is not entry and state["timeline"]["running"] is True

    def test_restore_mid_song_still_carries_on(self, rig):  # noqa: F811
        client, app_module, _ = rig
        stack, a, *_ = _show(client, app_module)
        sid = stack["id"]
        cue = _ok(client.post(f"/api/cue_stacks/{sid}/go"))["state"]["current"]
        entry = app_module._active_cue_lists[a["id"]]
        _ok(client.post("/api/blackout", json={}))
        state = _ok(client.post(f"/api/cue_stacks/{sid}/go",
                                json={"cue": cue["id"], "resume": True, "from": cue["id"]}))["state"]
        assert app_module._active_cue_lists[a["id"]] is entry and entry["clock"]["paused"] is False
        assert state["blackout"] is False and state["timeline"]["running"] is True
