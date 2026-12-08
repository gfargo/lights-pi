"""ctx.on_event (extensions.py, event_bus.Listener, docs/EXTENSIONS.md#events).

Delivery runs on real threads here; the eventlet side is the "events" scenario
of _eventlet_stress.py.
"""
import queue
import re
import threading
from pathlib import Path

import event_bus
import extensions as ext
import pytest
from flask import Flask

_CONTROL_SERVER = Path(__file__).resolve().parent.parent


class FakeEP:
    def __init__(self, name, register):
        self.name, self._register, self.dist = name, register, None

    def load(self):
        return self._register


class Log:
    def __init__(self):
        self.lines = []

    def __getattr__(self, level):
        return lambda event, **kw: self.lines.append((level, event, kw))

    def events(self, name):
        return [kw for _level, event, kw in self.lines if event == name]


class Threads:
    """The loader's spawner, keeping hold of the threads it starts."""

    def __init__(self):
        self.started = []

    def __call__(self, target, name):
        thread = threading.Thread(target=target, name=name, daemon=True)
        self.started.append(thread)
        thread.start()


class Inbox:
    """A callback whose calls a test can wait for."""

    def __init__(self):
        self.calls = queue.Queue()

    def __call__(self, event_type, data):
        self.calls.put((event_type, data))

    def take(self, n):
        return [self.calls.get(timeout=2) for _ in range(n)]

    def seq(self, n):
        return [data["n"] for _type, data in self.take(n)]


@pytest.fixture
def bus():
    return event_bus.EventBus()


@pytest.fixture
def load(tmp_path, bus):
    """load(name=register, ...) -> (registry, log, spawner). Not yet started."""
    registries = []

    def _load(**registers):
        log = Log()
        core = ext.Core(data_dir=tmp_path, log=log, events=bus)
        registry = ext.load_all(Flask("test"), core, {},
                                entry_points=[FakeEP(n, r) for n, r in registers.items()])
        registries.append(registry)
        return registry, log, Threads()

    yield _load
    for registry in registries:
        for rec in registry.records:
            registry.unload(rec.name)


def _start(registry, spawn):
    registry.start_services(spawn=spawn, spawn_native=spawn)


def _stop(registry, spawn, *names):
    """Unload and wait for delivery to end, so "nothing more" can be asserted."""
    for name in names:
        assert registry.unload(name)
    for thread in spawn.started:
        thread.join(timeout=2)
        assert not thread.is_alive(), thread.name


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------

def test_one_call_per_event_in_publish_order_for_the_asked_types(bus, load):
    inbox = Inbox()
    registry, _log, spawn = load(a=lambda ctx: ctx.on_event(["cue_stack", "scene_activated"], inbox))
    _start(registry, spawn)
    for n in range(50):
        bus.publish("cue_stack" if n % 2 else "scene_activated", {"n": n})
        bus.publish("channel_change", {"n": -1})
    got = inbox.take(50)
    assert [data["n"] for _t, data in got] == list(range(50))
    assert [t for t, _d in got[:2]] == ["scene_activated", "cue_stack"]
    _stop(registry, spawn, "a")
    assert inbox.calls.empty()


def test_one_type_may_be_given_as_a_string(bus, load):
    inbox = Inbox()
    registry, _log, spawn = load(a=lambda ctx: ctx.on_event("effects", inbox))
    _start(registry, spawn)
    bus.publish("effects", {"n": 1})
    assert inbox.seq(1) == [1]


def test_events_before_the_services_start_wait_for_them(bus, load):
    inbox = Inbox()
    registry, _log, spawn = load(a=lambda ctx: ctx.on_event("qlc_reconnect", inbox))
    bus.publish("qlc_reconnect", {"n": 1})
    assert spawn.started == [] and inbox.calls.empty()
    _start(registry, spawn)
    assert inbox.seq(1) == [1]


def test_subscribing_after_the_start(bus, load):
    contexts, inbox = [], Inbox()
    registry, _log, spawn = load(a=contexts.append)
    _start(registry, spawn)
    contexts[0].on_event("effects", inbox)
    bus.publish("effects", {"n": 1})
    assert inbox.seq(1) == [1]


def test_each_callback_gets_its_own_copy(bus, load):
    inbox = Inbox()

    def vandal(_type, data):
        data["running"].append("mine")
        inbox("vandal", data)

    registry, _log, spawn = load(a=lambda ctx: ctx.on_event("effects", vandal),
                                 b=lambda ctx: ctx.on_event("effects", inbox))
    sse = bus.subscribe()
    _start(registry, spawn)
    bus.publish("effects", {"running": [1]})
    seen = {t: d["running"] for t, d in inbox.take(2)}
    assert seen["effects"] == [1]
    assert sse.get_nowait()["data"]["running"] == [1]


# ---------------------------------------------------------------------------
# Isolation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("error", [RuntimeError("boom"), SystemExit(3)])
def test_a_failing_callback_affects_only_that_call(bus, load, error):
    broken, good = Inbox(), Inbox()

    def explode(event_type, data):
        broken(event_type, data)
        raise error

    registry, log, spawn = load(a=lambda ctx: ctx.on_event("effects", explode),
                                b=lambda ctx: ctx.on_event("effects", good))
    _start(registry, spawn)
    for n in range(20):
        bus.publish("effects", {"n": n})
    assert good.seq(20) == list(range(20))
    assert broken.seq(20) == list(range(20))
    _stop(registry, spawn, "a", "b")
    # Logged once, not once per event.
    [line] = log.events("extension_event_failed")
    assert line["extension"] == "a" and line["event_type"] == "effects"
    assert type(error).__name__ in line["error"]


def test_a_slow_callback_holds_up_only_itself(bus, load):
    release, entered, slow, fast = threading.Event(), threading.Event(), Inbox(), Inbox()

    def stuck(event_type, data):
        entered.set()
        release.wait(timeout=5)
        slow(event_type, data)

    registry, log, spawn = load(a=lambda ctx: ctx.on_event("effects", stuck),
                                b=lambda ctx: ctx.on_event("effects", fast))
    sse = bus.subscribe()
    _start(registry, spawn)
    bus.publish("effects", {"n": 0})
    assert entered.wait(timeout=2)
    # Far past the stuck subscriber's queue: publish never blocks.
    total = event_bus.EventBus._QUEUE_MAXSIZE + 100
    for n in range(1, total):
        bus.publish("effects", {"n": n})
        assert fast.seq(1) == ([0] if n == 1 else [n - 1])
        sse.get_nowait()
    release.set()
    delivered = slow.seq(event_bus.EventBus._QUEUE_MAXSIZE + 1)
    assert delivered == list(range(len(delivered)))        # the oldest, still in order
    _stop(registry, spawn, "a", "b")
    [line] = log.events("extension_event_dropped")
    assert line["extension"] == "a" and line["count"] == total - 1 - event_bus.EventBus._QUEUE_MAXSIZE


def test_other_types_never_fill_a_subscribers_queue(bus, load):
    inbox = Inbox()
    registry, log, spawn = load(a=lambda ctx: ctx.on_event("cue_stack", inbox))
    for _ in range(event_bus.EventBus._QUEUE_MAXSIZE * 2):
        bus.publish("audio_level", {"level": 1})
    bus.publish("cue_stack", {"n": 1})
    _start(registry, spawn)
    assert inbox.seq(1) == [1]
    assert log.events("extension_event_dropped") == []


# ---------------------------------------------------------------------------
# Ending a subscription
# ---------------------------------------------------------------------------

def test_no_delivery_after_unload_even_of_what_was_queued(bus, load):
    contexts, gone, kept = [], Inbox(), Inbox()
    release, entered = threading.Event(), threading.Event()

    def first_waits(event_type, data):
        entered.set()
        release.wait(timeout=5)
        gone(event_type, data)

    def register_a(ctx):
        contexts.append(ctx)
        ctx.on_event("effects", first_waits)

    registry, _log, spawn = load(a=register_a, b=lambda ctx: ctx.on_event("effects", kept))
    _start(registry, spawn)
    for n in range(5):
        bus.publish("effects", {"n": n})
    assert entered.wait(timeout=2)
    assert registry.unload("a")
    release.set()
    bus.publish("effects", {"n": 5})
    assert kept.seq(6) == list(range(6))
    _stop(registry, spawn, "a", "b")
    assert gone.seq(1) == [0]                # the call already running finished
    assert gone.calls.empty()
    assert len(bus._subscribers) == 0
    with pytest.raises(ext.ExtensionError):
        contexts[0].on_event("effects", gone)


def test_unload_of_an_unknown_extension(load):
    registry, _log, _spawn = load()
    assert registry.unload("nope") is False


def test_unsubscribe_function_ends_one_subscription(bus, load):
    contexts, a, b = [], Inbox(), Inbox()
    registry, _log, spawn = load(x=contexts.append)
    _start(registry, spawn)
    stop_a = contexts[0].on_event("effects", a)
    contexts[0].on_event("effects", b)
    stop_a()
    stop_a()
    bus.publish("effects", {"n": 1})
    assert b.seq(1) == [1] and a.calls.empty()


def test_a_callback_may_unsubscribe_itself(bus, load):
    inbox, stop = Inbox(), []

    def once(event_type, data):
        inbox(event_type, data)
        stop[0]()

    registry, _log, spawn = load(a=lambda ctx: stop.append(ctx.on_event("effects", once)))
    _start(registry, spawn)
    bus.publish("effects", {"n": 1})
    bus.publish("effects", {"n": 2})
    assert inbox.seq(1) == [1]
    spawn.started[0].join(timeout=2)
    assert not spawn.started[0].is_alive() and inbox.calls.empty()


def test_register_raising_leaves_no_subscription(bus, load):
    def register(ctx):
        ctx.on_event("effects", lambda *_: None)
        raise RuntimeError("no")

    registry, _log, _spawn = load(a=register)
    assert registry.records[0].status == ext.STATUS_FAILED
    assert bus._subscribers == []


@pytest.mark.parametrize("types,callback", [
    ("no_such_event", print), (["effects", "nope"], print), ([], print), ("effects", None),
])
def test_bad_subscription_fails_the_extension(bus, load, types, callback):
    registry, _log, _spawn = load(a=lambda ctx: ctx.on_event(types, callback))
    assert registry.records[0].status == ext.STATUS_FAILED
    assert bus._subscribers == []


# ---------------------------------------------------------------------------
# The list of event types
# ---------------------------------------------------------------------------

def test_event_types_are_the_ones_the_server_publishes():
    source = (_CONTROL_SERVER / "app.py").read_text()
    emitted = set(re.findall(r'_emit\(\s*"([a-z_]+)"', source))
    # The mic's events are published directly, under names picked at run time.
    emitted |= set(re.findall(r'name, data = "(audio_[a-z]+)"', source))
    assert emitted == set(event_bus.EVENT_TYPES)


def test_event_types_are_documented():
    docs = (_CONTROL_SERVER.parent / "docs" / "EXTENSIONS.md").read_text()
    assert [t for t in event_bus.EVENT_TYPES if f"`{t}`" not in docs] == []
