"""Show-day resilience: where the show was, so a restart can pick it up.

Pure helpers, no I/O. app.py captures the running show (cue stack
position, blackout, running effects, cue lists and their clocks) about once
a second, writes it to show_state.json when it changes, and reads it back
when the control server starts.

What comes back after a restart:
  - the cue stack position, automatically: it changes nothing on stage, and
    the next GO carries on from the right cue;
  - running effects and cue lists, only when someone presses Resume (they
    move the lights, so an unattended reboot never starts them on its own).
    A cue list comes back paused where it was.
  - blackout: if the show was blacked out, the look saved before the
    blackout is not put back after a reboot.

A saved file:
    {"version": 1, "saved_at": 1796048462.3,
     "stack": {"id": 2, "cue_id": "c7"} | null,
     "blackout": false,
     "effects": [3, 5],
     "cue_lists": [{"id": 4, "pos_ms": 83000, "paused": false}]}
"""
import json

VERSION = 1
MAX_AGE_S = 4 * 3600         # older than this is a different day, not an interrupted show
MAX_ITEMS = 50
POSITION_STEP_MS = 5000     # a playing cue list's saved position is at most this far behind


def capture(*, stack_id, cue_id, blackout: bool, effect_ids, cue_lists, now: float) -> dict:
    """The show as it is now. *cue_lists* is [{"id", "pos_ms", "paused"}]."""
    stack = {"id": stack_id, "cue_id": cue_id} if stack_id is not None and cue_id is not None else None
    lists = [{"id": int(cl["id"]), "pos_ms": max(0, int(cl["pos_ms"])), "paused": bool(cl["paused"])}
             for cl in cue_lists][:MAX_ITEMS]
    return {
        "version": VERSION,
        "saved_at": now,
        "stack": stack,
        "blackout": bool(blackout),
        "effects": sorted(int(e) for e in effect_ids)[:MAX_ITEMS],
        "cue_lists": sorted(lists, key=lambda cl: cl["id"]),
    }


def fingerprint(state: dict | None) -> tuple:
    """What has to change for the file to be rewritten. A playing cue list's
    position moves all the time, so it counts by the moment it started (to a
    second, which catches a jump) and by POSITION_STEP_MS steps, so the file
    is never more than that behind; a paused one by where it stopped."""
    if not state:
        return ()
    lists = []
    for cl in state.get("cue_lists") or []:
        if cl["paused"]:
            lists.append((cl["id"], True, cl["pos_ms"]))
        else:
            lists.append((cl["id"], False, round(state["saved_at"] - cl["pos_ms"] / 1000.0),
                          cl["pos_ms"] // POSITION_STEP_MS))
    stack = state.get("stack") or {}
    return (stack.get("id"), stack.get("cue_id"), bool(state.get("blackout")),
            tuple(state.get("effects") or ()), tuple(lists))


def is_idle(state: dict | None) -> bool:
    """Nothing to come back to."""
    return not state or (not state.get("stack") and not state.get("blackout")
                         and not state.get("effects") and not state.get("cue_lists"))


def _int(value):
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse(text: str) -> dict | None:
    """A saved file, cleaned up; None when it isn't one."""
    try:
        raw = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("version") != VERSION:
        return None
    try:
        saved_at = float(raw.get("saved_at"))
    except (TypeError, ValueError):
        return None
    stack = None
    rs = raw.get("stack")
    if isinstance(rs, dict) and _int(rs.get("id")) is not None and rs.get("cue_id") not in (None, ""):
        stack = {"id": _int(rs["id"]), "cue_id": rs["cue_id"]}
    effects = [e for e in (_int(x) for x in (raw.get("effects") or [])) if e is not None]
    lists = []
    for cl in raw.get("cue_lists") or []:
        if not isinstance(cl, dict):
            continue
        cl_id, pos = _int(cl.get("id")), _int(cl.get("pos_ms"))
        if cl_id is None or pos is None:
            continue
        lists.append({"id": cl_id, "pos_ms": max(0, pos), "paused": bool(cl.get("paused"))})
    return {"version": VERSION, "saved_at": saved_at, "stack": stack,
            "blackout": bool(raw.get("blackout")), "effects": effects[:MAX_ITEMS],
            "cue_lists": lists[:MAX_ITEMS]}


def fresh(state: dict | None, now: float, max_age_s: float = MAX_AGE_S) -> bool:
    """Saved recently enough to belong to the show that was interrupted.

    A file "from the future" means the clock is behind, not that the file is
    stale: the Pi 3 has no RTC, so after a brown-out reboot its clock can run
    behind the last save until NTP syncs (#163). That counts as fresh."""
    return bool(state) and now - state["saved_at"] <= max_age_s


def resume_plan(state: dict | None, *, now: float, stacks: list, effects: list, cue_lists: list,
                max_age_s: float = MAX_AGE_S) -> dict | None:
    """What a restart can bring back, against what still exists. None when
    there's nothing (or the file is too old). *stacks* are saved cue stacks
    (with "cues"), *effects* saved effects, *cue_lists* saved cue lists."""
    if not fresh(state, now, max_age_s) or is_idle(state):
        return None
    plan: dict = {"saved_at": state["saved_at"], "age_s": max(0, int(now - state["saved_at"])),
                  "blackout": state["blackout"], "stack": None, "effects": [], "cue_lists": []}
    if state["stack"]:
        stack = next((s for s in stacks if s["id"] == state["stack"]["id"]), None)
        cues = (stack or {}).get("cues") or []
        index = next((i for i, c in enumerate(cues) if c.get("id") == state["stack"]["cue_id"]), None)
        if index is not None:
            plan["stack"] = {"id": stack["id"], "name": stack["name"], "cue_id": cues[index]["id"],
                             "index": index, "number": cues[index].get("number")}
    by_id = {e["id"]: e for e in effects}
    plan["effects"] = [{"id": i, "name": by_id[i]["name"]} for i in state["effects"] if i in by_id]
    lists_by_id = {cl["id"]: cl for cl in cue_lists}
    for cl in state["cue_lists"]:
        found = lists_by_id.get(cl["id"])
        if found:
            plan["cue_lists"].append({"id": cl["id"], "name": found.get("name", f"Cue list {cl['id']}"),
                                      "pos_ms": cl["pos_ms"], "was_paused": cl["paused"]})
    if not plan["stack"] and not plan["effects"] and not plan["cue_lists"] and not plan["blackout"]:
        return None
    return plan


def needs_action(plan: dict | None) -> bool:
    """Whether Resume would do anything (the stack position comes back by itself)."""
    return bool(plan) and bool(plan["effects"] or plan["cue_lists"])


def running(stack_state: dict | None, cue_list_ids) -> dict:
    """``GET /api/show/running``: is a show running? Yes while a cue stack is
    on a cue or any cue list plays (paused ones count: the show is not
    over). *stack_state* is what ``GET /api/cue_stacks/active`` answers."""
    stack = stack_state or {}
    on_cue = bool(stack.get("active") and stack.get("current"))
    lists = sorted(int(i) for i in cue_list_ids or ())
    info = stack.get("stack") or {}
    current = stack.get("current") or {}
    return {
        "running": on_cue or bool(lists),
        "cue_stack": ({"id": info.get("id"), "name": info.get("name"),
                       "cue": current.get("number_text") or current.get("id")} if on_cue else None),
        "cue_lists": lists,
    }
