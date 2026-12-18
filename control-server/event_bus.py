"""Minimal thread-safe pub/sub event bus for the SSE endpoint, OSC feedback and
extensions (:class:`Listener`).

Publishing never blocks: each subscriber has a bounded queue, and events for a
full one are dropped. Under eventlet the lock and queues are green, so
everything here runs on the hub; the QLC+ asyncio-loop thread hands its events
over with app._call_on_hub() (see app._emit).
"""
import contextlib
import copy
import json
import queue
import threading
import time

# Every event type the server publishes. Extensions can subscribe to these
# (docs/EXTENSIONS.md#events); tests/test_event_listener.py keeps the list in
# step with app.py.
EVENT_TYPES: tuple[str, ...] = (
    "audio_bpm", "audio_level", "audio_onset",
    "channel_change",
    "chase_started", "chase_stopped",
    "chat_tools_changed",
    "cue_stack", "cue_stack_modified",
    "effects", "effects_speed", "effects_tempo",
    "flash_state",
    "grand_master", "master_changed",
    "group_modified",
    "midi_dispatch", "midi_mapping_modified",
    "qlc_disconnect", "qlc_process", "qlc_reconnect", "qlc_watchdog",
    "scene_activated",
    "show_changed", "show_resume",
    "snapshot_saved",
    "tempo_source",
)

# ---------------------------------------------------------------------------
# Filter helpers (pure — unit-testable without Flask)
# ---------------------------------------------------------------------------

# Map friendly filter token → set of event type strings it enables
_FILTER_MAP: dict[str, set[str]] = {
    "channels": {"channel_change"},
    "scenes":   {"scene_activated"},
    "groups":   {"group_modified"},
    "qlc":      {"qlc_disconnect", "qlc_reconnect"},
    "status":   {"service_status"},
    "audio":    {"audio_state", "audio_level", "audio_bpm", "audio_onset"},
    "effects":  {"effects", "effects_speed", "effects_tempo"},
    "flash":    {"flash_state"},
    "master":   {"grand_master"},
    "tempo":    {"tempo_source"},
    "chases":   {"chase_started", "chase_stopped"},
    "cues":     {"cue_stack", "cue_stack_modified"},
    "show":     {"show_changed"},
}


def parse_filter(raw: str | None) -> set | None:
    """Convert a comma-separated filter query param into a set of event types.

    Returns None when *raw* is absent/empty (means "all events").
    Unknown tokens are silently ignored.

    >>> parse_filter(None) is None
    True
    >>> parse_filter("") is None
    True
    >>> parse_filter("scenes,channels") == {"scene_activated", "channel_change"}
    True
    >>> parse_filter("qlc") == {"qlc_disconnect", "qlc_reconnect"}
    True
    """
    if not raw:
        return None
    types: set[str] = set()
    for token in raw.split(","):
        token = token.strip().lower()
        if token in _FILTER_MAP:
            types |= _FILTER_MAP[token]
    return types if types else None


# ---------------------------------------------------------------------------
# SSE wire-format helper (pure — unit-testable without Flask)
# ---------------------------------------------------------------------------

def format_sse(event_type: str, data: dict) -> str:
    """Return a properly-framed SSE string for one event.

    The ``data:`` field is JSON-encoded on a single line; the block is
    terminated by a blank line as required by the SSE spec.

    >>> s = format_sse("ping", {"ok": True})
    >>> s.startswith("event: ping\\n")
    True
    >>> s.endswith("\\n\\n")
    True
    """
    payload = json.dumps(data, separators=(",", ":"))
    return f"event: {event_type}\ndata: {payload}\n\n"


# ---------------------------------------------------------------------------
# Event bus
# ---------------------------------------------------------------------------

class _SubscriberQueue(queue.Queue):
    """One subscriber's queue: the types it takes (None for all) and how many
    events it lost by being full."""

    def __init__(self, maxsize: int, types: frozenset | None) -> None:
        super().__init__(maxsize=maxsize)
        self.types = types
        self.dropped = 0


class EventBus:
    """Thread-safe, non-blocking pub/sub bus backed by per-subscriber queues."""

    _QUEUE_MAXSIZE = 500

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: list[_SubscriberQueue] = []

    # -- publisher side ------------------------------------------------------

    def publish(self, event_type: str, data: dict) -> None:
        """Publish an event to every current subscriber that takes its type.

        Stamps a ``timestamp`` (epoch milliseconds) onto *data* in-place,
        then puts ``{"type": event_type, "data": data}`` into each queue.
        Drops on full queues — never blocks the caller.
        """
        data.setdefault("timestamp", int(time.time() * 1000))
        envelope = {"type": event_type, "data": data}
        with self._lock:
            subscribers = list(self._subscribers)
        for q in subscribers:
            if q.types is not None and event_type not in q.types:
                continue
            try:
                q.put_nowait(envelope)
            except queue.Full:
                q.dropped += 1  # slow/dead client — drop

    # -- subscriber side -----------------------------------------------------

    def subscribe(self, types=None) -> queue.Queue:
        """Register a new subscriber and return its queue. With *types*, only
        events of those types are queued, so others can't fill it."""
        q = _SubscriberQueue(self._QUEUE_MAXSIZE, None if types is None else frozenset(types))
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        """Remove a subscriber queue (idempotent)."""
        with self._lock:
            try:
                self._subscribers.remove(q)
            except ValueError:
                pass


# ---------------------------------------------------------------------------
# Callback subscribers
# ---------------------------------------------------------------------------

class Listener:
    """Calls ``callback(event_type, data)`` once for each published event of
    *types*, in publish order, from a queue of its own.

    :meth:`run` is the delivery loop. Give each listener its own thread (a
    green one under eventlet, never the QLC+ loop thread), so a slow or
    failing callback holds up nothing but its own later events. *data* is a
    private copy.

    ``report(problem, **fields)`` hears of a callback that raised
    (``"failed"``) and of events lost to a full queue (``"dropped"``), each at
    most once in :attr:`REPORT_EVERY_S`, with the running total as ``count``.
    """

    REPORT_EVERY_S = 60.0

    def __init__(self, bus: EventBus, types, callback, report=None) -> None:
        self.types = frozenset(types)
        self.closed = False
        self.failures = 0
        self._bus = bus
        self._callback = callback
        self._report = report
        self._next_report: dict[str, float] = {}
        self._reported_dropped = 0
        self._queue = bus.subscribe(self.types)

    def run(self) -> None:
        """Deliver until :meth:`close`."""
        while True:
            envelope = self._queue.get()
            if self.closed:
                return
            if self._queue.dropped > self._reported_dropped:
                self._tell("dropped", count=self._queue.dropped)
            self._deliver(envelope["type"], envelope["data"])
            # A backlog must not keep the hub from everyone else.
            time.sleep(0)

    def _deliver(self, event_type: str, data: dict) -> None:
        try:
            self._callback(event_type, copy.deepcopy(data))
        except BaseException as e:  # SystemExit and eventlet.Timeout included
            self.failures += 1
            self._tell("failed", event_type=event_type, error=f"{type(e).__name__}: {e}", count=self.failures)

    def _tell(self, problem: str, **fields) -> None:
        now = time.monotonic()
        if self._report is None or now < self._next_report.get(problem, 0.0):
            return
        self._next_report[problem] = now + self.REPORT_EVERY_S
        if problem == "dropped":
            self._reported_dropped = fields["count"]
        with contextlib.suppress(Exception):
            self._report(problem, **fields)

    def close(self) -> None:
        """Unsubscribe. No callback starts after this; one already running
        finishes. Safe to call twice, and from the callback itself."""
        if self.closed:
            return
        self.closed = True
        self._bus.unsubscribe(self._queue)
        # Wake run() if it is waiting, making room if the queue is full.
        while True:
            try:
                self._queue.put_nowait(None)
                return
            except queue.Full:
                with contextlib.suppress(queue.Empty):
                    self._queue.get_nowait()
