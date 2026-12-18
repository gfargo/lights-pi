"""Trigger bindings: "when this happens, do that".

Pure: no Flask, eventlet or app.py import. A binding ties a trigger (from
``connections.Trigger``: MIDI, OSC, or one an extension declares) to an
action (``connections.Action``: the core's own, or an extension's), with the
values the action takes. app.py stores them (``triggers.json``, part of a
show snapshot), listens on ``connections.TriggerHook`` and runs what matches
through a :class:`Runner`.

A binding::

    {"id": "b1a2b3c4", "name": "GO on pad 1", "enabled": true,
     "trigger": {"id": "midi_note", "match": {"number": 36, "channel": 1, "pressed": true}},
     "action": {"id": "cue_stack_go", "values": {"stack": "Main"}},
     "cooldown_s": 0}

- ``match`` holds values the trigger must carry for the binding to run. A
  value left out matches anything. Text is compared as it is, numbers as
  numbers.
- An action value is fixed, or ``{"from": "<trigger value id>"}`` to take it
  from the trigger, with an optional ``"scale": [in_lo, in_hi, out_lo,
  out_hi]`` for a number (a MIDI fader's 0-127 to a percent, say).
- ``cooldown_s`` runs the binding at most once in so many seconds.
"""

from __future__ import annotations

import collections
import math
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

import connections

MAX_BINDINGS = 200
MAX_NAME = 60
MAX_COOLDOWN_S = 3600
LEARN_S = 30.0               # how long Learn waits for a trigger
PENDING_KEPT = 4             # firings of one binding waiting while it runs; older ones are dropped

_BINDING_ID_RE = re.compile(r"^b[0-9a-f]{6,16}$")
# A trigger or action id: a built-in's, or <extension>.<id>.
_REF_RE = re.compile(r"^(?:[a-z][a-z0-9_-]{0,31}\.)?[a-z][a-z0-9_-]{0,31}$")

# What Learn keeps of a built-in trigger's values: what says which control it
# was, not where the control was when it was moved. Other triggers keep their
# text and true-or-false values; a number is taken to be a level.
LEARN_KEEPS = {
    "midi_note": ("number", "channel", "pressed"),
    "midi_control": ("number", "channel"),
    "osc_message": ("address",),
}


def new_id() -> str:
    return "b" + secrets.token_hex(4)


# ---------------------------------------------------------------------------
# Checking what is saved
# ---------------------------------------------------------------------------

def _param_map(params: Iterable[Any]) -> dict[str, str]:
    """{id: type} from Param objects or their JSON."""
    out = {}
    for p in params:
        pid = p["id"] if isinstance(p, Mapping) else p.id
        kind = p.get("type", "text") if isinstance(p, Mapping) else p.type
        out[pid] = kind
    return out


def _fixed(key: str, kind: str, value: Any) -> Any:
    """A fixed value for a param of type *kind*. Raises ValueError."""
    if kind == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{key} must be true or false")
        return value
    if kind == "number":
        return connections._number(key, value)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be text")
    return value[:connections.MAX_RAW]


def parse_binding(raw: Any, triggers: Mapping[str, Iterable[Any]], actions: Mapping[str, Iterable[Any]],
                  *, binding_id: str | None = None) -> dict:
    """A binding as sent by the editor, checked against the declared
    *triggers* and *actions* ({id: params}). Returns the binding to store,
    with *binding_id* (a new one when None). Raises ValueError."""
    if not isinstance(raw, Mapping):
        raise ValueError("A binding must be an object")
    unknown = set(raw) - {"id", "name", "enabled", "trigger", "action", "cooldown_s"}
    if unknown:
        raise ValueError(f"Unknown field: {', '.join(sorted(map(str, unknown)))}")

    trigger = raw.get("trigger")
    if not isinstance(trigger, Mapping) or not isinstance(trigger.get("id"), str):
        raise ValueError('trigger must be {"id", "match"}')
    tid = trigger["id"]
    if tid not in triggers:
        raise ValueError(f"No trigger named {tid}")
    tparams = _param_map(triggers[tid])
    match_raw = trigger.get("match") or {}
    if not isinstance(match_raw, Mapping):
        raise ValueError("trigger.match must be an object")
    match = {}
    for key, value in match_raw.items():
        if key not in tparams:
            raise ValueError(f"The trigger carries no value {key}")
        if value is None or value == "":
            continue
        match[key] = _fixed(key, tparams[key], value)

    action = raw.get("action")
    if not isinstance(action, Mapping) or not isinstance(action.get("id"), str):
        raise ValueError('action must be {"id", "values"}')
    aid = action["id"]
    if aid not in actions:
        raise ValueError(f"No action named {aid}")
    aparams = _param_map(actions[aid])
    values_raw = action.get("values") or {}
    if not isinstance(values_raw, Mapping):
        raise ValueError("action.values must be an object")
    values: dict[str, Any] = {}
    for key, value in values_raw.items():
        if key not in aparams:
            raise ValueError(f"The action takes no value {key}")
        if value is None or value == "":
            continue
        if isinstance(value, Mapping):
            values[key] = _parse_from(key, aparams[key], value, tparams)
        else:
            values[key] = _fixed(key, aparams[key], value)

    name = connections.one_line(raw.get("name") or "", MAX_NAME)
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be true or false")
    cooldown = raw.get("cooldown_s", 0) or 0
    cooldown = connections._number("cooldown_s", cooldown)
    if not 0 <= cooldown <= MAX_COOLDOWN_S:
        raise ValueError(f"cooldown_s must be from 0 to {MAX_COOLDOWN_S}")
    return {"id": binding_id or new_id(), "name": name, "enabled": enabled,
            "trigger": {"id": tid, "match": match}, "action": {"id": aid, "values": values},
            "cooldown_s": cooldown}


def _parse_from(key: str, kind: str, value: Mapping[str, Any], tparams: Mapping[str, str]) -> dict:
    unknown = set(value) - {"from", "scale"}
    if unknown:
        raise ValueError(f"{key}: unknown field {', '.join(sorted(map(str, unknown)))}")
    source = value.get("from")
    if source not in tparams:
        raise ValueError(f"{key}: the trigger carries no value {source!r}")
    have = tparams[source]
    if kind == "bool" and have != "bool":
        raise ValueError(f"{key} needs a true-or-false value from the trigger")
    if kind == "number" and have != "number":
        raise ValueError(f"{key} needs a number from the trigger")
    out: dict[str, Any] = {"from": source}
    scale = value.get("scale")
    if scale is not None:
        if kind != "number":
            raise ValueError(f"{key}: only a number can be scaled")
        if not isinstance(scale, list | tuple) or len(scale) != 4:
            raise ValueError(f"{key}: scale is [in_lo, in_hi, out_lo, out_hi]")
        scale = [connections._number(f"{key} scale", n) for n in scale]
        if scale[0] == scale[1]:
            raise ValueError(f"{key}: the scale's two input ends must differ")
        out["scale"] = scale
    return out


def load(data: Any) -> list[dict]:
    """The bindings in a stored file's JSON (a restored snapshot's, say),
    checked again: what the trigger declares can't be known here, so every
    value is checked for its shape (text, a number, true or false, or a
    well-formed value from the trigger). A malformed entry is left out, not
    fatal. One naming a trigger or an action that isn't there now (an
    extension that was removed) is kept, and doesn't run."""
    items = data.get("bindings") if isinstance(data, Mapping) else None
    if not isinstance(items, list):
        return []
    out = []
    for b in items[:MAX_BINDINGS]:
        try:
            out.append(_stored(b))
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    return out


def _stored(b: Any) -> dict:
    """One stored binding, checked. Raises ValueError."""
    if not (isinstance(b, Mapping) and isinstance(b.get("id"), str) and _BINDING_ID_RE.match(b["id"])
            and isinstance(b.get("trigger"), Mapping) and isinstance(b.get("action"), Mapping)
            and isinstance(b["trigger"].get("id"), str) and _REF_RE.match(b["trigger"]["id"])
            and isinstance(b["action"].get("id"), str) and _REF_RE.match(b["action"]["id"])):
        raise ValueError("not a binding")
    match_raw = b["trigger"].get("match") or {}
    values_raw = b["action"].get("values") or {}
    if not isinstance(match_raw, Mapping) or not isinstance(values_raw, Mapping):
        raise ValueError("match and values must be objects")
    match = {_key(k): _plain(k, v) for k, v in match_raw.items()}
    values = {}
    for key, value in values_raw.items():
        _key(key)
        if isinstance(value, Mapping):
            source = value.get("from")
            if not isinstance(source, str) or not _KEY_RE.match(source):
                raise ValueError("bad from")
            kind = "number" if value.get("scale") is not None else "text"
            values[key] = _parse_from(key, kind, value, {source: kind})
        else:
            values[key] = _plain(key, value)
    return {"id": b["id"], "name": connections.one_line(b.get("name") or "", MAX_NAME),
            "enabled": b.get("enabled") is not False,
            "trigger": {"id": b["trigger"]["id"], "match": match},
            "action": {"id": b["action"]["id"], "values": values},
            "cooldown_s": _cooldown(b.get("cooldown_s"))}


_KEY_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def _key(key: Any) -> str:
    if not isinstance(key, str) or not _KEY_RE.match(key):
        raise ValueError(f"bad value id {key!r}")
    return key


def _plain(key: str, value: Any) -> Any:
    """A stored fixed value: text, true or false, or a finite number."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value[:connections.MAX_RAW]
    return connections._number(key, value)


def _cooldown(value: Any) -> float:
    try:
        n = connections._number("cooldown_s", value or 0)
    except ValueError:
        return 0
    return n if 0 <= n <= MAX_COOLDOWN_S else 0


# ---------------------------------------------------------------------------
# A trigger fired: which bindings, with what values
# ---------------------------------------------------------------------------

def _same(want: Any, got: Any) -> bool:
    if isinstance(want, bool) or isinstance(got, bool):
        return isinstance(want, bool) and isinstance(got, bool) and want == got
    if isinstance(want, int | float) and isinstance(got, int | float):
        return math.isclose(want, got, rel_tol=0, abs_tol=1e-9)
    return want == got


def matches(binding: Mapping[str, Any], event: Mapping[str, Any]) -> bool:
    """Whether *event* (``{"id", "values"}`` from TriggerHook, with its full
    id) sets off *binding*."""
    if not binding.get("enabled", True):
        return False
    trigger = binding["trigger"]
    if trigger["id"] != event_id(event):
        return False
    values = event.get("values") or {}
    return all(key in values and _same(want, values[key]) for key, want in trigger["match"].items())


def event_id(event: Mapping[str, Any]) -> str:
    """The full id of the trigger an event is from. ``Trigger.record`` puts
    the full id in ``id`` already; this also takes an own id with
    ``extension``."""
    tid = str(event.get("id") or "")
    ext = event.get("extension")
    return tid if not ext or tid.startswith(f"{ext}.") else connections.full_id(ext, tid)


def scaled(value: float, scale: list) -> float:
    in_lo, in_hi, out_lo, out_hi = scale
    if in_hi == in_lo:          # refused when saved and loaded; never a division by zero here
        return out_lo
    t = (value - in_lo) / (in_hi - in_lo)
    t = min(1.0, max(0.0, t))
    out = out_lo + t * (out_hi - out_lo)
    return round(out, 4)


def action_values(binding: Mapping[str, Any], trigger_values: Mapping[str, Any] | None) -> dict[str, Any]:
    """The values to run the action with. A value taken from the trigger
    that the trigger didn't carry (or a Test, with no trigger) is left out."""
    out: dict[str, Any] = {}
    trigger_values = trigger_values or {}
    for key, value in binding["action"]["values"].items():
        if not isinstance(value, Mapping):
            out[key] = value
            continue
        got = trigger_values.get(value.get("from"))
        if got is None:
            continue
        scale = value.get("scale")
        if scale and isinstance(got, int | float) and not isinstance(got, bool):
            got = scaled(got, scale)
        out[key] = got
    return out


def learned(event: Mapping[str, Any]) -> dict:
    """What Learn fills in from a fired trigger: ``{"id", "match"}``."""
    tid = event_id(event)
    values = event.get("values") or {}
    keep = LEARN_KEEPS.get(tid)
    if keep is not None:
        match = {k: values[k] for k in keep if values.get(k) is not None}
    else:
        match = {k: v for k, v in values.items() if isinstance(v, str | bool)}
    return {"id": tid, "match": match}


def midi_mapping_overlap(binding: Mapping[str, Any], mappings: Iterable[Mapping[str, Any]]) -> bool:
    """Whether a MIDI tab mapping answers the same control as *binding*,
    so both run. Bindings number channels 1-16; mappings store 0-15."""
    tid = binding["trigger"]["id"]
    kind = {"midi_note": "note", "midi_control": "cc"}.get(tid)
    if kind is None:
        return False
    match = binding["trigger"]["match"]
    number, channel = match.get("number"), match.get("channel")
    for m in mappings:
        inp = m.get("input") if isinstance(m, Mapping) else None
        if not isinstance(inp, Mapping) or inp.get("type") != kind:
            continue
        if number is not None and inp.get("number") != number:
            continue
        mapped = inp.get("channel")
        if channel is not None and mapped is not None and mapped != channel - 1:
            continue
        return True
    return False


# ---------------------------------------------------------------------------
# Learn
# ---------------------------------------------------------------------------

class Learn:
    """Waits for the next trigger. One at a time: starting again starts over."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._until = 0.0
        self._found: dict | None = None
        self._lock = threading.Lock()

    def start(self, seconds: float = LEARN_S) -> None:
        with self._lock:
            self._until = self._clock() + seconds
            self._found = None

    def cancel(self) -> None:
        with self._lock:
            self._until = 0.0

    def heard(self, event: Mapping[str, Any]) -> None:
        with self._lock:
            if self._found is None and self._clock() < self._until:
                self._found = learned(event)
                self._until = 0.0

    def state(self) -> dict:
        with self._lock:
            left = max(0.0, self._until - self._clock())
            return {"learning": left > 0, "seconds_left": round(left, 1), "found": self._found}


# ---------------------------------------------------------------------------
# Running bindings
# ---------------------------------------------------------------------------

class Runner:
    """Runs what fired bindings ask for, off the caller.

    One run of a binding at a time: a firing while it runs waits, and only
    the last :data:`PENDING_KEPT` wait, so a fader moved fast ends on where it
    stopped, and an action that sets off its own trigger (an app answering a
    change we made) can't run away. A binding with a cooldown is skipped
    until it is over.

    *start(fn)* runs ``fn()`` on a worker of its own (a green thread under
    eventlet). *run(binding, values)* does the action; it raises or returns
    ``(ok, message)``. *wanted(binding, mark)* is asked just before each run
    from the queue: False drops it (the binding was deleted or turned off, or
    a blackout came after it fired; *mark* is what :meth:`fire` was given).
    Each binding keeps its count and last result, in memory.
    """

    def __init__(self, start: Callable[[Callable[[], None]], None],
                 run: Callable[[dict, dict], Any], clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time,
                 wanted: Callable[[dict, Any], bool] | None = None):
        self._start = start
        self._run = run
        self._wanted = wanted
        self._clock = clock
        self._wall = wall
        self._lock = threading.Lock()
        self._busy: set[str] = set()
        self._pending: dict[str, collections.deque] = {}
        self._last_run: dict[str, float] = {}
        self.results: dict[str, dict] = {}     # binding id -> {"at", "ok", "message", "count"}

    def fire(self, binding: dict, values: dict, mark: Any = None) -> bool:
        """Queue one run. False when the cooldown skipped it."""
        bid = binding["id"]
        now = self._clock()
        with self._lock:
            cooldown = binding.get("cooldown_s") or 0
            if cooldown and now - self._last_run.get(bid, -math.inf) < cooldown:
                return False
            self._last_run[bid] = now
            self._pending.setdefault(bid, collections.deque(maxlen=PENDING_KEPT)).append((binding, values, mark))
            if bid in self._busy:
                return True
            self._busy.add(bid)
        self._start(lambda: self._drain(bid))
        return True

    def _drain(self, bid: str) -> None:
        while True:
            with self._lock:
                queue = self._pending.get(bid)
                if not queue:
                    self._busy.discard(bid)
                    self._pending.pop(bid, None)
                    return
                binding, values, mark = queue.popleft()
            try:
                wanted = self._wanted is None or self._wanted(binding, mark)
            except Exception:       # noqa: BLE001 - can't tell: don't run it
                wanted = False
            if wanted:
                self.run_now(binding, values)

    def run_now(self, binding: dict, values: dict) -> dict:
        """Run the action here and note how it went. Never raises."""
        try:
            outcome = self._run(binding, values)
            ok, message = outcome if isinstance(outcome, tuple) else (True, "")
        except Exception as e:      # noqa: BLE001 - one action's failure is its own
            ok, message = False, f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        with self._lock:
            old = self.results.get(binding["id"]) or {"count": 0}
            result = {"at": self._wall(), "ok": bool(ok), "message": connections.one_line(message),
                      "count": old["count"] + 1}
            self.results[binding["id"]] = result
        return result

    def drop(self, binding_id: str) -> None:
        """Drop the firings of a binding still waiting to run."""
        with self._lock:
            queue = self._pending.get(binding_id)
            if queue:
                queue.clear()

    def forget(self, keep: Iterable[str]) -> None:
        """Drop what is kept for bindings that are gone, waiting firings
        included."""
        keep = set(keep)
        with self._lock:
            for queue in [q for b, q in self._pending.items() if b not in keep]:
                queue.clear()
            for store in (self.results, self._last_run):
                for bid in [b for b in store if b not in keep]:
                    store.pop(bid, None)
