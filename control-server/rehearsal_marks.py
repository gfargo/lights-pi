"""Rehearsal markers on a cue list: the pure half.

During a test run the operator drops a marker at the playback time ("the
drop is late", "too blue here") from Show mode or the timeline editor, then
works through them in the editor afterwards. A marker is a time and a short
note; it is never a cue and never changes one.

Markers live in their own store, keyed by cue list id, so saving the cues
(PATCH /api/cue_lists/<id>) can't drop or reorder them:

    {"next_id": 4, "by_list": {"7": [{"id": 3, "at_ms": 61250, "note": "...",
                                      "resolved": false, "created_at": 1765000000.0}]}}

app.py owns the file, the lock and the routes; everything here is
side-effect free so it can be tested on its own.
"""
from __future__ import annotations

import math

NOTE_MAX_CHARS = 280
MAX_MARKS_PER_LIST = 500
MAX_TIME_MS = 24 * 3600 * 1000


def empty_store() -> dict:
    return {"next_id": 1, "by_list": {}}


def coerce_store(data) -> dict:
    """A store read off disk, made safe to use: bad entries are dropped."""
    if not isinstance(data, dict):
        return empty_store()
    by_list = data.get("by_list")
    clean: dict[str, list[dict]] = {}
    top = 0
    if isinstance(by_list, dict):
        for key, marks in by_list.items():
            if not isinstance(marks, list):
                continue
            kept = []
            for m in marks:
                mark = _coerce_mark(m)
                if mark is not None:
                    kept.append(mark)
                    top = max(top, mark["id"])
            if kept:
                clean[str(key)] = sort_marks(kept)
    next_id = data.get("next_id")
    if not isinstance(next_id, int) or isinstance(next_id, bool) or next_id <= top:
        next_id = top + 1
    return {"next_id": next_id, "by_list": clean}


def _coerce_mark(m) -> dict | None:
    if not isinstance(m, dict):
        return None
    mid = m.get("id")
    if not isinstance(mid, int) or isinstance(mid, bool) or mid < 1:
        return None
    at_ms = parse_at_ms(m.get("at_ms"))
    if at_ms is None:
        return None
    note = clean_note(m.get("note"))
    created = m.get("created_at")
    return {
        "id": mid,
        "at_ms": at_ms,
        "note": note if note is not None else "",
        "resolved": bool(m.get("resolved")),
        "created_at": float(created) if isinstance(created, (int, float)) and not isinstance(created, bool) else None,
    }


def parse_at_ms(value) -> int | None:
    """A marker time in whole ms, 0 to 24 h; None when it isn't one."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    if value < 0 or value > MAX_TIME_MS:
        return None
    return int(round(value))


def clean_note(value) -> str | None:
    """A note as stored: one line, trimmed, capped. None when *value* isn't text."""
    if value is None:
        return ""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    return text[:NOTE_MAX_CHARS]


def sort_marks(marks: list[dict]) -> list[dict]:
    return sorted(marks, key=lambda m: (m["at_ms"], m["id"]))


def marks_for(store: dict, cl_id) -> list[dict]:
    return list(store["by_list"].get(str(cl_id), []))


def add_mark(store: dict, cl_id, at_ms, note=None, now: float | None = None) -> tuple[dict | None, str | None]:
    """Add a marker. Returns (mark, None) or (None, error). Mutates *store*."""
    at = parse_at_ms(at_ms)
    if at is None:
        return None, "at_ms must be a time in ms between 0 and 24 h"
    text = clean_note(note)
    if text is None:
        return None, "note must be text"
    marks = store["by_list"].setdefault(str(cl_id), [])
    if len(marks) >= MAX_MARKS_PER_LIST:
        return None, f"A cue list holds at most {MAX_MARKS_PER_LIST} markers; delete some first"
    mark = {"id": store["next_id"], "at_ms": at, "note": text, "resolved": False, "created_at": now}
    store["next_id"] += 1
    marks.append(mark)
    store["by_list"][str(cl_id)] = sort_marks(marks)
    return mark, None


def update_mark(store: dict, cl_id, mark_id: int, changes: dict) -> tuple[dict | None, str | None]:
    """Change a marker's note, resolved flag or time. Returns (mark, None) or (None, error)."""
    marks = store["by_list"].get(str(cl_id), [])
    mark = next((m for m in marks if m["id"] == mark_id), None)
    if mark is None:
        return None, "not found"
    if not isinstance(changes, dict):
        return None, "body must be an object"
    updated = dict(mark)
    if "note" in changes:
        text = clean_note(changes["note"])
        if text is None:
            return None, "note must be text"
        updated["note"] = text
    if "resolved" in changes:
        if not isinstance(changes["resolved"], bool):
            return None, "resolved must be true or false"
        updated["resolved"] = changes["resolved"]
    if "at_ms" in changes:
        at = parse_at_ms(changes["at_ms"])
        if at is None:
            return None, "at_ms must be a time in ms between 0 and 24 h"
        updated["at_ms"] = at
    mark.update(updated)
    store["by_list"][str(cl_id)] = sort_marks(marks)
    return mark, None


def delete_mark(store: dict, cl_id, mark_id: int) -> dict | None:
    """Remove one marker; returns it, or None when there was none."""
    key = str(cl_id)
    marks = store["by_list"].get(key, [])
    mark = next((m for m in marks if m["id"] == mark_id), None)
    if mark is None:
        return None
    rest = [m for m in marks if m["id"] != mark_id]
    if rest:
        store["by_list"][key] = rest
    else:
        store["by_list"].pop(key, None)
    return mark


def clear_resolved(store: dict, cl_id) -> int:
    """Drop every resolved marker on a list; returns how many went."""
    key = str(cl_id)
    marks = store["by_list"].get(key, [])
    rest = [m for m in marks if not m["resolved"]]
    gone = len(marks) - len(rest)
    if rest:
        store["by_list"][key] = rest
    else:
        store["by_list"].pop(key, None)
    return gone


def drop_list(store: dict, cl_id) -> bool:
    """Forget a deleted cue list's markers."""
    return store["by_list"].pop(str(cl_id), None) is not None


def serialize(mark: dict, format_time) -> dict:
    out = dict(mark)
    out["at"] = format_time(mark["at_ms"])
    return out


def summary(marks: list[dict]) -> dict:
    open_count = sum(1 for m in marks if not m["resolved"])
    return {"total": len(marks), "open": open_count, "resolved": len(marks) - open_count}
