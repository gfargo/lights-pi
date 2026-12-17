"""Connections, triggers and actions: what the server talks to, what can
happen there and what can be done there.

Pure: no Flask, eventlet or app.py import. An extension declares these
through its :class:`extensions.ExtensionContext`; built-in MIDI and OSC use
the same calls. ``extensions.Registry`` collects them for
``GET /api/connections``, the Connections page.

- A :class:`Connection` is an app or a device: a state, a line of detail and
  its last messages each way, kept in memory only.
- A :class:`Trigger` is something that can happen ("MIDI note"), with the
  values it carries. Firing one records it and tells the :class:`TriggerHook`.
- An :class:`Action` is something that can be done. They are only listed
  today; nothing runs them yet.

Text that came from outside (messages, details, values) is kept as it was
given, up to ``MAX_RAW`` characters, and cleaned when it is shown: a secret
is struck from the whole text first, so a cut can't leave half of one.
"""

from __future__ import annotations

import collections
import contextlib
import math
import numbers
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

# What a status may say. "waiting": switched on, with nobody there yet.
STATES = ("connected", "waiting", "off", "error")
UNKNOWN_STATE = "unknown"       # a connection that declared no status
PARAM_TYPES = ("text", "number", "bool")

MESSAGES_KEPT = 10              # each way, per connection
MAX_PARAMS = 12
MAX_TEXT = 200                  # characters of a message, a note, a detail or a value, as shown
MAX_RAW = 1000                  # ... and as kept

# How long the page waits for the statuses, all together, and how long one
# that didn't answer is left alone. The wait doubles each time it happens, so
# a status that always hangs can't slow every refresh or pile up calls.
STATUS_TIMEOUT_S = 1.0
STATUS_HOLD_S = 10.0
STATUS_HOLD_MAX_S = 300.0

_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")

Strike = Callable[[str], str]   # takes the known secrets out of a text


def _as_is(text: str) -> str:
    return text


def one_line(value: Any, limit: int = MAX_TEXT) -> str:
    """*value* as one line of at most *limit* characters."""
    text = " ".join(str("" if value is None else value).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def raw_text(value: Any) -> str:
    """*value* as it is kept until shown. Never raises."""
    try:
        return str("" if value is None else value)[:MAX_RAW]
    except Exception as e:      # noqa: BLE001 - whatever its __str__ does
        return f"(unreadable: {type(e).__name__})"


# ---------------------------------------------------------------------------
# Parameters: the values a trigger carries or an action takes
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Param:
    id: str
    label: str
    type: str = "text"

    def to_json(self) -> dict[str, str]:
        return {"id": self.id, "label": self.label, "type": self.type}


def parse_params(params: Iterable[Mapping[str, Any]] | None) -> tuple[Param, ...]:
    """The declared parameters: a list of ``{"id", "label", "type"}``, the
    last two optional. Raises ValueError."""
    if params is None:
        return ()
    if isinstance(params, str | bytes | Mapping):
        raise ValueError('params must be a list of {"id", "label", "type"}')
    out: list[Param] = []
    for raw in params:
        if not isinstance(raw, Mapping):
            raise ValueError('each of params must be {"id", "label", "type"}')
        unknown = set(raw) - {"id", "label", "type"}
        if unknown:
            raise ValueError(f"unknown key in params: {', '.join(sorted(map(str, unknown)))}")
        pid, kind = raw.get("id"), raw.get("type", "text")
        if not isinstance(pid, str) or not _ID_RE.match(pid):
            raise ValueError(f"bad param id {pid!r}: use a-z, 0-9, - and _")
        if any(p.id == pid for p in out):
            raise ValueError(f"param {pid!r} declared twice")
        if kind not in PARAM_TYPES:
            raise ValueError(f"param type must be one of {', '.join(PARAM_TYPES)}")
        out.append(Param(pid, one_line(raw.get("label"), 40) or pid, kind))
    if len(out) > MAX_PARAMS:
        raise ValueError(f"at most {MAX_PARAMS} params")
    return tuple(out)


def clean_values(params: Iterable[Param], values: Mapping[str, Any]) -> dict[str, Any]:
    """*values* checked against *params*. None leaves a value out, as does
    not giving it. Raises ValueError for one that isn't declared or is of the
    wrong type."""
    by_id = {p.id: p for p in params}
    out: dict[str, Any] = {}
    for key, value in values.items():
        param = by_id.get(key)
        if param is None:
            raise ValueError(f"unknown value: {key}")
        if value is None:
            continue
        if param.type == "bool":
            if not isinstance(value, bool):
                raise ValueError(f"{key} must be true or false")
            out[key] = value
        elif param.type == "number":
            out[key] = _number(key, value)
        else:
            if not isinstance(value, str):
                raise ValueError(f"{key} must be text")
            out[key] = value[:MAX_RAW]
    return out


def _number(key: str, value: Any) -> int | float:
    """A plain int or float (a numpy one is converted, so it is JSON)."""
    if isinstance(value, bool) or not isinstance(value, numbers.Real):
        raise ValueError(f"{key} must be a number")
    try:
        number = int(value) if isinstance(value, numbers.Integral) else float(value)
        finite = math.isfinite(number)
    except OverflowError:
        finite = False
    if not finite:
        raise ValueError(f"{key} must be a finite number")
    return number


# ---------------------------------------------------------------------------
# Connections
# ---------------------------------------------------------------------------

class MessageLog:
    """The last messages one way, newest first when read.

    A message with a *key* replaces the kept one with the same key and counts
    up, so a fader being moved takes one line instead of all ten.
    """

    def __init__(self, size: int = MESSAGES_KEPT):
        self._items: collections.deque[dict] = collections.deque(maxlen=size)
        self._lock = threading.Lock()

    def add(self, text: str, *, at: float, note: str = "", ok: bool = True, key: str | None = None) -> None:
        entry = {"at": at, "text": text, "note": note, "ok": ok, "count": 1, "key": key}
        with self._lock:
            if key is not None:
                old = next((m for m in self._items if m["key"] == key), None)
                if old is not None:
                    entry["count"] = old["count"] + 1
                    self._items.remove(old)
            self._items.append(entry)

    def to_json(self, strike: Strike = _as_is) -> list[dict]:
        with self._lock:
            items = list(self._items)
        return [{"at": m["at"], "text": one_line(strike(m["text"])), "note": one_line(strike(m["note"])),
                 "ok": m["ok"], "count": m["count"]} for m in reversed(items)]


def full_id(extension: str | None, own_id: str) -> str:
    """The id the API uses: ``<extension>.<id>``, or just the id for a
    built-in, which an extension's can never be (its own has no dot)."""
    return f"{extension}.{own_id}" if extension else own_id


@dataclass
class Connection:
    id: str
    extension: str | None           # None for a built-in
    title: str
    status: Callable[[], Any] | None = field(default=None, repr=False)
    settings: tuple[str, ...] = ()  # keys of the extension's own settings
    pair: Callable[[], Any] | None = field(default=None, repr=False)
    incoming: MessageLog = field(default_factory=MessageLog, repr=False)
    outgoing: MessageLog = field(default_factory=MessageLog, repr=False)
    pairing: bool = False
    # A status that didn't answer is not asked again until _ask_at.
    _ask_at: float = 0.0
    _hold_s: float = STATUS_HOLD_S

    def asks_at(self, now: float) -> bool:
        """Whether to call its status now (``time.monotonic()``)."""
        return self.status is not None and now >= self._ask_at

    def answered(self, now: float, timed_out: bool) -> None:
        if timed_out:
            self._ask_at = now + self._hold_s
            self._hold_s = min(self._hold_s * 2, STATUS_HOLD_MAX_S)
        else:
            self._hold_s = STATUS_HOLD_S

    def to_json(self, state: str, detail: str, strike: Strike = _as_is) -> dict[str, Any]:
        return {"id": self.id, "extension": self.extension, "title": self.title,
                "state": state, "detail": one_line(strike(detail)),
                "received": self.incoming.to_json(strike), "sent": self.outgoing.to_json(strike),
                "settings": list(self.settings), "can_pair": self.pair is not None}


class ConnectionHandle:
    """What ``add_connection`` returns: a way to note the messages that went
    over it. Both calls are safe from any thread and never raise; they keep
    the message for the Connections page and do nothing else with it."""

    def __init__(self, connection: Connection, call_on_hub: Callable[..., None]):
        self.id = connection.id
        self._connection = connection
        self._call_on_hub = call_on_hub

    def received(self, text: Any, *, note: Any = "", ok: bool = True, key: str | None = None) -> None:
        """A message that came in. *note* is shown beside it (who sent it,
        what it did); ``ok=False`` marks one that wasn't understood. Messages
        with the same *key* share a line: use it for a fader."""
        self._note(self._connection.incoming, text, note, ok, key)

    def sent(self, text: Any, *, note: Any = "", ok: bool = True, key: str | None = None) -> None:
        """A message that went out; ``ok=False`` marks one that failed."""
        self._note(self._connection.outgoing, text, note, ok, key)

    def _note(self, log: MessageLog, text: Any, note: Any, ok: bool, key: str | None) -> None:
        self._call_on_hub(log.add, raw_text(text), at=time.time(), note=raw_text(note), ok=bool(ok),
                          key=None if key is None else raw_text(key))


def read_status(result: Any) -> tuple[str, str]:
    """(state, detail) from what a status callable returned: a state, a
    ``(state, detail)`` pair or ``{"state", "detail"}``. Anything else is an
    error that says so."""
    state, detail = result, ""
    if isinstance(result, tuple | list) and len(result) == 2:
        state, detail = result
    elif isinstance(result, Mapping):
        state, detail = result.get("state"), result.get("detail")
    if not isinstance(state, str) or state not in STATES:
        return "error", f"The status gave none of: {', '.join(STATES)}"
    return state, raw_text(detail)


def read_pair_result(result: Any) -> tuple[bool, str]:
    """(ok, message) from what a pairing callable returned: ``(ok, message)``
    or ``{"ok", "message"}``. Anything else is a failure that says so."""
    if isinstance(result, Mapping):
        result = (result.get("ok"), result.get("message"))
    if isinstance(result, tuple | list) and len(result) == 2 and isinstance(result[0], bool):
        return result[0], raw_text(result[1])
    return False, "The pairing gave no answer"


# ---------------------------------------------------------------------------
# Triggers and actions
# ---------------------------------------------------------------------------

@dataclass
class Trigger:
    id: str
    extension: str | None
    label: str
    params: tuple[Param, ...] = ()
    connection: str | None = None   # the full id of the connection it belongs to
    count: int = 0
    last: dict | None = None        # {"at", "values"}

    def record(self, values: dict[str, Any], at: float) -> dict[str, Any]:
        """Note one firing. Returns the event for :class:`TriggerHook`."""
        self.count += 1
        self.last = {"at": at, "values": values}
        return {"id": self.id, "extension": self.extension, "at": at, "values": values}

    def to_json(self, strike: Strike = _as_is) -> dict[str, Any]:
        last = self.last
        if last is not None:
            last = {"at": last["at"], "values": {k: one_line(strike(v)) if isinstance(v, str) else v
                                                 for k, v in last["values"].items()}}
        return {"id": self.id, "extension": self.extension, "connection": self.connection, "label": self.label,
                "params": [p.to_json() for p in self.params], "count": self.count, "last": last}


@dataclass(frozen=True)
class Action:
    id: str
    extension: str | None
    label: str
    run: Callable[[dict], Any] = field(repr=False, compare=False)
    params: tuple[Param, ...] = ()
    connection: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {"id": self.id, "extension": self.extension, "connection": self.connection, "label": self.label,
                "params": [p.to_json() for p in self.params]}


class TriggerHook:
    """Where the core hears of fired triggers. Not for extensions, and not on
    the event stream.

    Listeners run on the hub, in the order they were added, inside the call
    that fired the trigger: one with work to do hands it on. One that raises
    is reported and doesn't keep the others from hearing of it.
    """

    def __init__(self) -> None:
        self._listeners: list[Callable[[dict], Any]] = []

    def listen(self, fn: Callable[[dict], Any]) -> Callable[[], None]:
        """Call ``fn({"id", "extension", "at", "values"})`` for every fired
        trigger, with a copy of its own. Returns a function that stops it."""
        self._listeners.append(fn)

        def stop() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(fn)
        return stop

    def publish(self, event: Mapping[str, Any], report: Callable[[Exception], None]) -> None:
        for fn in tuple(self._listeners):
            try:
                fn({**event, "values": dict(event["values"])})
            except Exception as e:      # noqa: BLE001 - one listener's failure is its own
                report(e)


# ---------------------------------------------------------------------------
# Built-in MIDI and OSC, as text
# ---------------------------------------------------------------------------

def midi_status(available: bool, ports: Iterable[str], error: str | None = None) -> tuple[str, str]:
    """*ports*: the controllers the listener has open."""
    if not available:
        return "off", "python-rtmidi isn't installed"
    names = list(ports)
    if error:
        return "error", f"Can't read the MIDI ports: {error}"
    if not names:
        return "waiting", "No controller plugged in"
    shown = ", ".join(names[:3])
    return "connected", shown if len(names) <= 3 else f"{shown} and {len(names) - 3} more"


def midi_message(msg: Mapping[str, Any]) -> tuple[str, str | None]:
    """(text, key) for a parsed MIDI message. Channels are 1-16, as printed
    on controllers; a fader's messages share a key."""
    channel = msg["channel"] + 1
    if msg["type"] == "cc":
        return f"CC {msg['number']} ch {channel} = {msg['value']}", f"cc:{channel}:{msg['number']}"
    if msg["type"] == "note_on":
        return f"Note {msg['number']} ch {channel} on, velocity {msg['value']}", None
    return f"Note {msg['number']} ch {channel} off", None


def osc_status(available: bool, enabled: bool, listening: bool, port: int, received: int) -> tuple[str, str]:
    if not available:
        return "off", "python-osc isn't installed"
    if not enabled:
        return "off", "Turned off (OSC_ENABLED=false)"
    if not listening:
        return "error", f"Couldn't open UDP port {port}"
    if not received:
        return "waiting", f"Listening on UDP {port}, nothing received yet"
    return "connected", f"UDP {port} · {received} received"


# Actions that follow a fader or a playhead: their messages share a line.
_OSC_LEVELS = frozenset({"set_channel", "set_master", "effects_speed", "cue_list_time"})
# Feedback that follows the master fader.
_OSC_LEVEL_FEEDBACK = frozenset({"/master", "/state/master"})


def osc_text(address: Any, args: Iterable[Any]) -> str:
    def show(arg: Any) -> str:
        return f"{arg:.4g}" if isinstance(arg, float) else raw_text(arg)
    return " ".join([raw_text(address), *(show(a) for a in list(args)[:4])])


def osc_received(source: str | None, address: Any, args: Iterable[Any], result: Mapping[str, Any]) -> dict[str, Any]:
    """The arguments of ``ConnectionHandle.received`` for a routed message."""
    ok, action = bool(result.get("ok")), str(result.get("action") or "")
    did = ("button released" if action == "release" else action.replace("_", " ")) if ok \
        else str(result.get("error") or "failed")
    return {"text": osc_text(address, args), "note": " · ".join(x for x in (source, did) if x), "ok": ok,
            "key": f"{source} {address}" if ok and action in _OSC_LEVELS else None}


def osc_sent(dest: tuple[str, int], address: str, value: Any, error: str | None = None) -> dict[str, Any]:
    """The arguments of ``ConnectionHandle.sent`` for a feedback message."""
    where = f"{dest[0]}:{dest[1]}"
    return {"text": osc_text(address, [value]), "note": f"{where} · {error}" if error else where,
            "ok": error is None, "key": f"{where} {address}" if address in _OSC_LEVEL_FEEDBACK else None}


def osc_values(address: Any, args: Iterable[Any], source: str | None) -> dict[str, Any]:
    """What an OSC message's trigger carries: its first argument as a number
    or as text."""
    first = next(iter(args), None)
    number = first if isinstance(first, int | float) and not isinstance(first, bool) and math.isfinite(first) else None
    return {"address": raw_text(address), "value": number,
            "text": first if isinstance(first, str) else None, "from": source}
