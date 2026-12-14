"""Timeline cue list transport (#142): pause, resume, start from any point,
follow an external clock.

Pure helpers. A clock is a small immutable dict:

    {"pos_ms": 12000.0,   # position at the anchor
     "anchor": 1700.25,   # monotonic seconds (app._transport_now) the position was taken at
     "paused": False,
     "gen": 3}            # bumped on every jump (seek, resume): the runner
                          # replays the look for the new position when it sees a new gen

app.py swaps the whole dict in one assignment, so the runner on the QLC+
loop thread never sees a half-updated clock.
"""

# Cues that set the look from scratch. Everything else (strobe, fade,
# colour tweaks) modifies whatever is on, so replaying from a point in the
# middle of a list starts at the last base cue and re-fires what came after.
BASE_ACTIONS = frozenset({"activate_scene", "start_chase", "blackout"})
MAX_REPLAY = 20                 # never fire more than this many cues at once on a jump
EPSILON_MS = 0.5                # float slack when the clock lands exactly on a cue


def new_clock(pos_ms: float, now: float, *, paused: bool = False, gen: int = 0) -> dict:
    return {"pos_ms": max(0.0, float(pos_ms)), "anchor": now, "paused": paused, "gen": gen}


def position(clock: dict, now: float) -> float:
    if clock["paused"]:
        return clock["pos_ms"]
    return clock["pos_ms"] + max(0.0, now - clock["anchor"]) * 1000


def pause(clock: dict, now: float) -> dict:
    if clock["paused"]:
        return clock
    return {**clock, "pos_ms": position(clock, now), "anchor": now, "paused": True}


def resume(clock: dict, now: float) -> dict:
    """Play from where it paused. A new gen, so the look is re-applied."""
    return {**clock, "anchor": now, "paused": False, "gen": clock["gen"] + 1}


def seek(clock: dict, pos_ms: float, now: float, *, paused: bool | None = None) -> dict:
    """Jump to *pos_ms*, keeping play/pause unless *paused* is given."""
    return {"pos_ms": max(0.0, float(pos_ms)), "anchor": now,
            "paused": clock["paused"] if paused is None else paused, "gen": clock["gen"] + 1}


def retime(clock: dict, pos_ms: float, now: float) -> dict:
    """Nudge the clock to an external source's time without a jump (same gen):
    small drift corrections shouldn't re-fire the current look."""
    return {**clock, "pos_ms": max(0.0, float(pos_ms)), "anchor": now, "paused": False}


def next_index(cues: list, pos_ms: float) -> int:
    """Index of the first cue still to fire at *pos_ms* (cues sorted by at_ms).
    A cue exactly at *pos_ms* counts as already due, so it is replayed, not
    scheduled."""
    for i, cue in enumerate(cues):
        if cue["at_ms"] > pos_ms + EPSILON_MS:
            return i
    return len(cues)


def replay_indexes(cues: list, pos_ms: float) -> list:
    """Cues to fire, in order, to show the look at *pos_ms*: the last base
    cue at or before it and every cue after that up to *pos_ms*."""
    upto = next_index(cues, pos_ms)
    if upto == 0:
        return []
    start = 0
    for i in range(upto - 1, -1, -1):
        if cues[i]["action"] in BASE_ACTIONS:
            start = i
            break
    picked = list(range(start, upto))
    return picked[-MAX_REPLAY:]


def effects_at(cues: list, pos_ms: float) -> list:
    """Effect refs a run would have going at *pos_ms*, from every
    start_effect / stop_effect at or before it (cues sorted by at_ms).

    The replay window starts at the last base cue, so a stop that came
    before it is never replayed; jumping or previewing uses this instead to
    stop effects that shouldn't be running any more. A stop with no effect
    (or "all") stops every effect."""
    on: list = []
    for cue in cues[:next_index(cues, pos_ms)]:
        action = cue.get("action")
        if action not in ("start_effect", "stop_effect"):
            continue
        params = cue.get("parameters") or {}
        ref = params.get("effect") or params.get("name") or params.get("id")
        key = str(ref).strip().lower() if ref not in (None, "") else ""
        if action == "start_effect":
            if key and key not in on:
                on.append(key)
        elif not key or key == "all":
            on = []
        elif key in on:
            on.remove(key)
    return on


def due_indexes(cues: list, start: int, pos_ms: float) -> list:
    """Cues from *start* whose time has come."""
    out = []
    for i in range(start, len(cues)):
        if cues[i]["at_ms"] <= pos_ms + EPSILON_MS:
            out.append(i)
        else:
            break
    return out


def sleep_for(cues: list, nxt: int, pos_ms: float, cap_s: float) -> float:
    """How long the runner can sleep: until the next cue, but never more
    than *cap_s*, so a pause or jump is picked up promptly."""
    if nxt >= len(cues):
        return cap_s
    wait = (cues[nxt]["at_ms"] - pos_ms) / 1000
    return max(0.0, min(wait, cap_s))


def parse_seconds(value) -> float | None:
    """A time from OSC or the API in seconds; None if it isn't one."""
    if isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if seconds != seconds or seconds < 0 or seconds > 24 * 3600:
        return None
    return seconds
