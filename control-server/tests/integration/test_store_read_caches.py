"""Cue lists, cue stacks and rehearsal markers are parsed once per version of
their file for the read-only routes that Show mode polls (_store_view).

Those routes share one parsed object, so none of them may change it, and a
file changed by anything else (a save, an outside write, a snapshot restore,
a corrupt file moved aside) must show on the next read.
"""
import copy
import json
import os

import pytest


def _ok(response, status=200):
    assert response.status_code == status, response.get_data(as_text=True)[:400]
    return response.get_json()


READ_ONLY_ROUTES = (
    "/api/cue_stacks/active",
    "/api/cue_stacks",
    "/api/cue_stacks?colors=1",
    "/api/cue_stacks/1",
    "/api/cue_stacks/Act%201",
    "/api/cue_lists",
    "/api/cue_lists?colors=1",
    "/api/cue_lists/active",
    "/api/cue_lists/1",
    "/api/cue_lists/Song%201",
    "/api/cue_lists/1/marks",
    "/api/cue_lists/2/marks",
)


@pytest.fixture
def show(flask_client, monkeypatch):
    """Two timelines with markers, a stack whose cues run one of them or a
    recorded look, the stack on its second cue and the first timeline playing."""
    client, _recorded = flask_client
    import app as app_module
    import cue_transport

    monkeypatch.setattr(app_module, "_active_cue_lists", {})
    monkeypatch.setattr(app_module, "_stack_rt", {
        "stack_id": None, "index": None, "cue_id": None, "run": 0,
        "fade": None, "following": False, "levels": {}, "overridden": set(), "blackout": False,
        "timeline": None, "fired": 0,
    })
    monkeypatch.setattr(app_module, "_store_view_cache", {})
    for n in (1, 2):
        _ok(client.post("/api/cue_lists", json={"name": f"Song {n}", "cues": [
            {"at": "0:00", "action": "blackout"},
            {"at": "0:04", "action": "fade", "parameters": {"channels": {"1": 200}, "duration": 2}}]}))
        _ok(client.post(f"/api/cue_lists/{n}/marks", json={"at_ms": 1000 * n, "note": "late"}), 201)
    stack = _ok(client.post("/api/cue_stacks", json={"name": "Act 1", "cues": [
        {"number": 1, "label": "Song", "look": {"cue_list": "1"}},
        {"number": 2, "label": "Wash", "look": {"values": {"1": 255, "2": 40}}, "fade": "2s"},
        {"number": 3, "label": "Next song", "look": {"cue_list": "Song 2"}}]}))["cue_stack"]
    app_module._stack_rt.update(stack_id=stack["id"], index=1, cue_id=stack["cues"][1]["id"])
    app_module._active_cue_lists[1] = {"clock": cue_transport.new_clock(0, 0.0), "cues_fired": []}
    return client, app_module


def _views(app_module):
    return {
        "lists": app_module._cue_lists_view(),
        "stacks": app_module._cue_stacks_view(),
        "marks": app_module._rehearsal_marks_view(),
    }


class TestReadOnlyRoutes:
    def test_routes_are_served_from_one_parse_and_never_change_it(self, show, monkeypatch):
        client, app_module = show
        before = _views(app_module)                      # parsed once, before any route runs
        frozen = copy.deepcopy(before)

        parses = []
        for name in ("_load_cue_lists", "_load_cue_stacks", "_read_rehearsal_marks"):
            real = getattr(app_module, name)
            monkeypatch.setattr(app_module, name, lambda real=real, name=name: parses.append(name) or real())

        for _ in range(2):
            for url in READ_ONLY_ROUTES:
                body = _ok(client.get(url))
                # Callers that edit what a route returned must not reach the cache.
                json.dumps(body)
        assert parses == []
        after = _views(app_module)
        for key in before:
            assert after[key] is before[key], f"{key} was parsed again"
        assert after == frozen

    def test_the_active_stack_state_is_a_copy(self, show):
        """The state goes out as an event (extensions get the object itself)."""
        _client, app_module = show
        frozen = copy.deepcopy(app_module._cue_stacks_view())
        state = app_module._cue_stack_state()
        state["current"]["look"]["values"]["1"] = 0
        state["next"]["look"]["cue_list"] = "elsewhere"
        assert app_module._cue_stacks_view() == frozen

    def test_routes_that_edit_still_work_on_their_own_copy(self, show):
        client, app_module = show
        _ok(client.get("/api/cue_stacks/1"))
        view = app_module._cue_stacks_view()
        _ok(client.patch("/api/cue_stacks/1", json={"name": "Act One"}))
        assert view["stacks"][0]["name"] == "Act 1"          # the old view was never touched
        assert _ok(client.get("/api/cue_stacks/1"))["cue_stack"]["name"] == "Act One"
        assert _ok(client.get("/api/cue_stacks/active"))["stack"]["name"] == "Act One"

        _ok(client.patch("/api/cue_lists/2", json={"name": "Encore"}))
        assert _ok(client.get("/api/cue_lists/2"))["cue_list"]["name"] == "Encore"
        mark = _ok(client.post("/api/cue_lists/2/marks", json={"at_ms": 500, "note": "new"}), 201)["mark"]
        assert mark["id"] in [m["id"] for m in _ok(client.get("/api/cue_lists/2/marks"))["marks"]]


def _rewrite_in_place(path, text):
    """Same inode, same size: only the modification time tells it changed."""
    before = os.stat(path)
    assert len(text.encode()) == before.st_size
    with open(path, "r+") as f:
        f.write(text)
    # A rewrite in the same clock tick as the read would keep the old time;
    # step it on so the test doesn't depend on the filesystem's resolution.
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000))
    after = os.stat(path)
    assert (after.st_ino, after.st_size) == (before.st_ino, before.st_size)


class TestOutsideChanges:
    def test_a_file_replaced_by_another_writer(self, show):
        client, app_module = show
        assert _ok(client.get("/api/cue_stacks/active"))["stack"]["name"] == "Act 1"
        data = json.loads(app_module.CUE_STACKS_FILE.read_text())
        data["stacks"][0]["name"] = "Act 1 (replaced)"
        tmp = app_module.CUE_STACKS_FILE.with_name("other-writer.tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, app_module.CUE_STACKS_FILE)
        assert _ok(client.get("/api/cue_stacks/active"))["stack"]["name"] == "Act 1 (replaced)"

    def test_a_same_size_rewrite(self, show):
        client, app_module = show
        assert _ok(client.get("/api/cue_lists/1"))["cue_list"]["name"] == "Song 1"
        path = app_module.CUE_LISTS_FILE
        _rewrite_in_place(path, path.read_text().replace('"Song 1"', '"Song 9"'))
        assert _ok(client.get("/api/cue_lists/1"))["cue_list"]["name"] == "Song 9"

        assert _ok(client.get("/api/cue_lists/1/marks"))["marks"][0]["note"] == "late"
        path = app_module.REHEARSAL_MARKS_FILE
        _rewrite_in_place(path, path.read_text().replace('"late"', '"LATE"'))
        assert _ok(client.get("/api/cue_lists/1/marks"))["marks"][0]["note"] == "LATE"

    def test_a_snapshot_restore(self, show, monkeypatch):
        """Restore writes each member over the live file (markers aren't one)."""
        client, app_module = show
        monkeypatch.setattr(app_module, "_restart_qlc", lambda: {"success": True})
        snap = _ok(client.post("/api/snapshots", json={"name": "Before the edits"}))["snapshot"]
        _ok(client.patch("/api/cue_stacks/1", json={"name": "Edited"}))
        _ok(client.patch("/api/cue_lists/1", json={"name": "Edited song"}))
        assert _ok(client.get("/api/cue_stacks/1"))["cue_stack"]["name"] == "Edited"
        assert _ok(client.get("/api/cue_lists/1"))["cue_list"]["name"] == "Edited song"

        _ok(client.post(f"/api/snapshots/{snap['file']}/restore", json={"confirm": True}))
        assert _ok(client.get("/api/cue_stacks/1"))["cue_stack"]["name"] == "Act 1"
        assert _ok(client.get("/api/cue_lists/1"))["cue_list"]["name"] == "Song 1"

    def test_a_deleted_file(self, show):
        client, app_module = show
        assert _ok(client.get("/api/cue_stacks"))["cue_stacks"]
        app_module.CUE_STACKS_FILE.unlink()
        assert _ok(client.get("/api/cue_stacks"))["cue_stacks"] == []

    @pytest.mark.parametrize("member", ["CUE_STACKS_FILE", "CUE_LISTS_FILE", "REHEARSAL_MARKS_FILE"])
    def test_a_corrupt_file_is_moved_aside_and_not_kept(self, show, member):
        client, app_module = show
        for url in READ_ONLY_ROUTES:
            _ok(client.get(url))
        path = getattr(app_module, member)
        good = path.read_text()
        tmp = path.with_name("broken.tmp")
        tmp.write_text("{not json")
        os.replace(tmp, path)
        assert _ok(client.get("/api/cue_stacks")) is not None
        assert _ok(client.get("/api/cue_lists")) is not None
        assert _ok(client.get("/api/cue_lists/active")) is not None
        client.get("/api/cue_lists/1/marks")
        assert not path.exists()                                   # moved aside, not served
        assert list(path.parent.glob(f"{path.name}.corrupt-*"))
        assert str(path) not in app_module._store_view_cache

        path.write_text(good)                                       # put back by hand
        assert _ok(client.get("/api/cue_stacks/1"))["cue_stack"]["name"] == "Act 1"
        assert _ok(client.get("/api/cue_lists/1"))["cue_list"]["name"] == "Song 1"
        assert _ok(client.get("/api/cue_lists/1/marks"))["marks"][0]["note"] == "late"
