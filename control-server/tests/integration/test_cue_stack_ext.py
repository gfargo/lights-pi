"""A cue's "ext" (installed extensions' own data) through every path a cue
takes: saving, editing, reordering, duplicating, recording, copying a stack,
snapshots and restore, the MCP tools, and the cue_stack event."""
import app as app_module
import cue_stack
import mcp_tools
import pytest

from tests.integration.test_cue_stack_routes import _make, _ok, rig  # noqa: F401  (rig is a fixture)

EXT = {"obs": {"scene": "Wide"}, "qlab": {"cue": "12"}}
LOOK = {"values": {"1": 255}}


def _cues(*extra):
    return [{"number": 1, "label": "One", "look": LOOK, "ext": EXT},
            {"number": 2, "label": "Two", "look": LOOK}, *extra]


def _read(client, stack="Act 1"):
    return _ok(client.get(f"/api/cue_stacks/{stack}"))["cue_stack"]["cues"]


def _ext_by_label(client, stack="Act 1"):
    return {c["label"]: c.get("ext") for c in _read(client, stack)}


def test_created_and_read_back(rig):  # noqa: F811
    client = rig[0]
    _make(client, _cues())
    assert _ext_by_label(client) == {"One": EXT, "Two": None}


def test_edit_reorder_and_duplicate(rig):  # noqa: F811
    client = rig[0]
    _make(client, _cues())
    one, two = _read(client)
    # The editor: reorder, renumber, edit, and copy a cue (no id on the copy).
    copy = {k: v for k, v in one.items() if k != "id"} | {"number": 3, "label": "One (copy)"}
    _ok(client.patch("/api/cue_stacks/Act 1", json={"cues": [
        {**two, "number": 1}, {**one, "number": 2, "fade_ms": 500}, copy]}))
    assert _ext_by_label(client) == {"Two": None, "One": EXT, "One (copy)": EXT}


def test_a_save_that_leaves_ext_out_keeps_it_and_an_empty_one_clears_it(rig):  # noqa: F811
    client = rig[0]
    _make(client, _cues())
    bare = [{k: v for k, v in c.items() if k != "ext"} for c in _read(client)]
    bare[0]["label"] = "Renamed"
    _ok(client.patch("/api/cue_stacks/Act 1", json={"cues": bare}))
    assert _ext_by_label(client)["Renamed"] == EXT
    _ok(client.patch("/api/cue_stacks/Act 1", json={"name": "Act 1", "description": "no cues sent"}))
    assert _ext_by_label(client)["Renamed"] == EXT

    cues = _read(client)
    cues[0]["ext"] = {}
    _ok(client.patch("/api/cue_stacks/Act 1", json={"cues": cues}))
    assert _ext_by_label(client)["Renamed"] is None
    assert "ext" not in _read(client)[0]


def test_record_keeps_ext_and_can_set_it(rig):  # noqa: F811
    client = rig[0]
    _make(client, _cues())
    _ok(client.post("/api/cue_stacks/Act 1/record", json={"number": 1}))
    assert _ext_by_label(client)["One"] == EXT
    _ok(client.post("/api/cue_stacks/Act 1/record", json={"number": 3, "label": "New", "ext": {"obs": {"scene": "B"}}}))
    assert _ext_by_label(client)["New"] == {"obs": {"scene": "B"}}
    bad = client.post("/api/cue_stacks/Act 1/record", json={"number": 4, "ext": "nope"})
    assert bad.status_code == 400 and "ext" in bad.get_json()["error"]


def test_copying_a_stack_takes_it_along(rig):  # noqa: F811
    """Exporting and copying are a read of the stack and a create."""
    client = rig[0]
    _make(client, _cues())
    _make(client, _read(client), name="Act 1 copy")
    assert _ext_by_label(client, "Act 1 copy") == {"One": EXT, "Two": None}


@pytest.mark.parametrize("ext", [[1], {"Obs": 1}, {"obs": "x" * 5000}, {"obs": [[[[[[1]]]]]]}])
def test_bad_ext_is_a_400_that_saves_nothing(rig, ext):  # noqa: F811
    client = rig[0]
    _make(client, _cues())
    created = client.post("/api/cue_stacks", json={"name": "Bad", "cues": [{"number": 1, "look": LOOK, "ext": ext}]})
    cues = _read(client)
    cues[0]["ext"] = ext
    patched = client.patch("/api/cue_stacks/Act 1", json={"cues": cues})
    for response in (created, patched):
        assert response.status_code == 400, response.get_data(as_text=True)
        body = response.get_json()
        assert "ext" in body["error"] and body["cue_errors"][0]["index"] == 0
    assert _ext_by_label(client) == {"One": EXT, "Two": None}


def test_nan_in_the_request_is_refused(rig):  # noqa: F811
    client = rig[0]
    r = client.post("/api/cue_stacks", content_type="application/json",
                    data='{"name": "N", "cues": [{"number": 1, "look": {"values": {"1": 1}}, "ext": {"obs": NaN}}]}')
    assert r.status_code == 400


def test_a_stack_file_without_ext_still_works(rig):  # noqa: F811
    client = rig[0]
    app_module._save_cue_stacks({"next_id": 2, "stacks": [{"id": 1, "name": "Old", "cues": [
        {"id": "aaaa", "number": 1, "label": "Old cue", "note": "", "look": LOOK,
         "fade_ms": 0, "fade_out_ms": None, "delay_ms": 0, "follow_ms": None}]}]})
    assert "ext" not in _read(client, "Old")[0]
    _ok(client.patch("/api/cue_stacks/Old", json={"cues": _read(client, "Old")}))
    state = _ok(client.post("/api/cue_stacks/Old/go"))["state"]
    assert state["current"]["label"] == "Old cue" and "ext" not in state["current"]


def test_go_and_its_event_carry_the_fired_cues_ext(rig):  # noqa: F811
    client = rig[0]
    _make(client, _cues())
    queue = app_module.EVENT_BUS.subscribe(frozenset({"cue_stack"}))
    try:
        state = _ok(client.post("/api/cue_stacks/Act 1/go"))["state"]
        assert state["current"]["ext"] == EXT
        data = queue.get(timeout=2)["data"]
    finally:
        app_module.EVENT_BUS.unsubscribe(queue)
    assert data["current"]["ext"] == EXT and data["next"]["label"] == "Two"
    assert data["fired"] == state["fired"]
    # The event's cue is a copy: the stored cue can't be changed through it.
    data["current"]["ext"]["obs"]["scene"] = "changed"
    assert _ext_by_label(client)["One"] == EXT


def test_snapshot_and_restore(rig):  # noqa: F811
    client = rig[0]
    _make(client, _cues())
    file = _ok(client.post("/api/snapshots", json={"name": "with ext"}))["snapshot"]["file"]
    cues = _read(client)
    cues[0]["ext"] = {}
    _ok(client.patch("/api/cue_stacks/Act 1", json={"cues": cues}))
    _ok(client.post(f"/api/snapshots/{file}/restore", json={"confirm": True}))
    assert _ext_by_label(client) == {"One": EXT, "Two": None}


def test_the_mcp_tools_an_ai_uses(rig, monkeypatch):  # noqa: F811
    """Chat and MCP agents replace the whole cues array; one that doesn't
    mention "ext" keeps it."""
    client = rig[0]

    def transport(method, path, body=None, params=None):
        return client.open(path, method=method, json=body, query_string=params).get_json()

    monkeypatch.setattr(mcp_tools, "_transport", transport)
    mcp_tools.create_cue_stack("Act 1", cues=_cues())
    cues = mcp_tools.describe_cue_stack("Act 1")["cue_stack"]["cues"]
    assert cues[0]["ext"] == EXT
    edited = [{k: c[k] for k in ("id", "number", "label", "look")} | {"fade": "2s"} for c in cues]
    assert mcp_tools.update_cue_stack("Act 1", cues=edited)["success"]
    after = mcp_tools.describe_cue_stack("Act 1")["cue_stack"]["cues"]
    assert after[0]["ext"] == EXT and after[0]["fade_ms"] == 2000
    mcp_tools.record_cue("Act 1", number=1)
    assert mcp_tools.describe_cue_stack("Act 1")["cue_stack"]["cues"][0]["ext"] == EXT


def test_a_timeline_cue_keeps_ext(rig):  # noqa: F811
    client = rig[0]
    _ok(client.post("/api/cue_lists", json={"name": "Song", "cues": [{"at": "0:00", "action": "blackout"}]}))
    _make(client, [{"number": 1, "cue_list": "Song", "ext": EXT}])
    assert _read(client)[0]["ext"] == EXT
    assert cue_stack.timeline_ref(_read(client)[0]) is not None
