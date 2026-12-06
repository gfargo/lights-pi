"""Rehearsal markers on a cue list: the pure helpers (rehearsal_marks.py)."""
import rehearsal_marks as rm


def _store_with(*times):
    store = rm.empty_store()
    for t in times:
        rm.add_mark(store, 7, t)
    return store


class TestParse:
    def test_times(self):
        assert rm.parse_at_ms(1500) == 1500
        assert rm.parse_at_ms(1500.6) == 1501
        assert rm.parse_at_ms("2500") == 2500
        assert rm.parse_at_ms(0) == 0

    def test_rejects(self):
        for bad in (None, True, -1, "abc", float("nan"), float("inf"), rm.MAX_TIME_MS + 1, [], {}):
            assert rm.parse_at_ms(bad) is None, bad

    def test_note_one_line_trimmed_and_capped(self):
        assert rm.clean_note("  drop  is\nlate ") == "drop is late"
        assert rm.clean_note(None) == ""
        assert rm.clean_note(42) is None
        assert len(rm.clean_note("x" * 1000)) == rm.NOTE_MAX_CHARS


class TestAdd:
    def test_ids_increase_and_marks_sort_by_time(self):
        store = _store_with(9000, 1000, 5000)
        marks = rm.marks_for(store, 7)
        assert [m["at_ms"] for m in marks] == [1000, 5000, 9000]
        assert sorted(m["id"] for m in marks) == [1, 2, 3]
        assert store["next_id"] == 4
        assert all(m["resolved"] is False and m["note"] == "" for m in marks)

    def test_keyed_per_list(self):
        store = rm.empty_store()
        rm.add_mark(store, 1, 100)
        rm.add_mark(store, "2", 200)
        assert [m["at_ms"] for m in rm.marks_for(store, "1")] == [100]
        assert [m["at_ms"] for m in rm.marks_for(store, 2)] == [200]

    def test_bad_input(self):
        store = rm.empty_store()
        assert rm.add_mark(store, 1, -5)[1]
        assert rm.add_mark(store, 1, 5, note=["x"])[1]
        assert store == rm.empty_store()

    def test_cap(self, monkeypatch):
        monkeypatch.setattr(rm, "MAX_MARKS_PER_LIST", 2)
        store = _store_with(1, 2)
        mark, err = rm.add_mark(store, 7, 3)
        assert mark is None and "at most 2" in err


class TestUpdateDelete:
    def test_note_resolve_and_retime(self):
        store = _store_with(1000, 5000)
        mark, err = rm.update_mark(store, 7, 1, {"note": "too blue", "resolved": True, "at_ms": 7000})
        assert err is None
        assert mark == {**mark, "note": "too blue", "resolved": True, "at_ms": 7000}
        assert [m["id"] for m in rm.marks_for(store, 7)] == [2, 1]   # re-sorted

    def test_update_errors_change_nothing(self):
        store = _store_with(1000)
        before = rm.marks_for(store, 7)[0].copy()
        assert rm.update_mark(store, 7, 1, {"resolved": "yes"})[1]
        assert rm.update_mark(store, 7, 1, {"note": "ok", "at_ms": -1})[1]
        assert rm.marks_for(store, 7)[0] == before
        assert rm.update_mark(store, 7, 99, {})[1] == "not found"
        assert rm.update_mark(store, 8, 1, {})[1] == "not found"

    def test_delete_and_clear_resolved(self):
        store = _store_with(1, 2, 3)
        assert rm.delete_mark(store, 7, 2)["at_ms"] == 2
        assert rm.delete_mark(store, 7, 2) is None
        rm.update_mark(store, 7, 1, {"resolved": True})
        assert rm.clear_resolved(store, 7) == 1
        assert [m["id"] for m in rm.marks_for(store, 7)] == [3]
        rm.delete_mark(store, 7, 3)
        assert store["by_list"] == {}

    def test_drop_list(self):
        store = _store_with(1)
        assert rm.drop_list(store, 7) is True
        assert rm.drop_list(store, 7) is False


class TestCoerce:
    def test_garbage(self):
        for bad in (None, [], "x", {"by_list": []}):
            assert rm.coerce_store(bad) == rm.empty_store()

    def test_drops_bad_marks_and_repairs_next_id(self):
        raw = {"next_id": 2, "by_list": {
            "7": [{"id": 5, "at_ms": 300, "note": "a"}, {"id": "x", "at_ms": 1}, {"id": 6, "at_ms": -1}, "nope"],
            "8": "nope",
            "9": [{"id": 3, "at_ms": 100, "note": 7, "resolved": 1, "created_at": True}],
        }}
        store = rm.coerce_store(raw)
        assert store["next_id"] == 6
        assert [m["id"] for m in rm.marks_for(store, 7)] == [5]
        assert rm.marks_for(store, 9) == [{"id": 3, "at_ms": 100, "note": "", "resolved": True, "created_at": None}]
        assert "8" not in store["by_list"]


def test_serialize_and_summary():
    store = _store_with(61250, 2000)
    rm.update_mark(store, 7, 2, {"resolved": True})
    marks = rm.marks_for(store, 7)
    assert rm.serialize(marks[1], lambda ms: f"{ms}ms")["at"] == "61250ms"
    assert rm.summary(marks) == {"total": 2, "open": 1, "resolved": 1}
