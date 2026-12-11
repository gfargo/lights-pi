"""/api/events ends when the server stops, and gives back its subscription.

gunicorn waits for open requests before a worker exits; an event stream that
never ended held every restart up for the whole graceful timeout."""
import importlib.util
import queue
import threading
from pathlib import Path

import pytest


@pytest.fixture
def app_module(patched_app, monkeypatch):
    import app
    monkeypatch.setattr(app, "_stream_stop_check", [lambda: False])
    return app


def _drain(response, timeout=10.0):
    """Read the whole stream in a thread; None if it didn't end in time."""
    got = []

    def read():
        for chunk in response.response:
            got.append(chunk.decode() if isinstance(chunk, bytes) else chunk)

    t = threading.Thread(target=read, daemon=True)
    t.start()
    t.join(timeout)
    return None if t.is_alive() else got


def test_the_stream_ends_when_the_server_stops(flask_client, app_module, monkeypatch):
    client, _ = flask_client
    monkeypatch.setattr(app_module, "SSE_STOP_POLL_S", 0.01)
    subscribers = len(app_module.EVENT_BUS._subscribers)
    stopping = threading.Event()
    app_module.set_stream_stop_check(stopping.is_set)

    response = client.get("/api/events?filter=scenes", buffered=False)
    stream = iter(response.response)
    assert next(stream).startswith(b": connected")
    assert len(app_module.EVENT_BUS._subscribers) == subscribers + 1
    app_module._emit("scene_activated", {"scene_id": 1, "scene_name": "A"})
    assert next(stream).startswith(b"event: scene_activated")
    stopping.set()
    assert _drain(response) is not None, "the stream kept running after the server began to stop"
    response.close()
    assert len(app_module.EVENT_BUS._subscribers) == subscribers


def test_a_client_that_goes_away_gives_back_its_subscription(flask_client, app_module):
    client, _ = flask_client
    subscribers = len(app_module.EVENT_BUS._subscribers)
    response = client.get("/api/events", buffered=False)
    assert next(iter(response.response)).startswith(b": connected")
    response.close()                       # what the server does when a write fails
    assert len(app_module.EVENT_BUS._subscribers) == subscribers


def _frames(gen):
    return [frame.split("\n", 1)[0] for frame in gen]


def test_sse_stream_heartbeats_after_a_quiet_spell_and_filters():
    import app

    q = queue.Queue()
    q.put({"type": "scene_activated", "data": {"scene_id": 1}})
    q.put({"type": "channel_change", "data": {}})
    now = [0.0]
    polls = [0]

    def clock():
        return now[0]

    def stopping():
        polls[0] += 1
        now[0] += 6.0                       # each empty poll is 6 s of quiet
        return polls[0] > 6

    out = _frames(app._sse_stream(q, {"scene_activated"}, lambda: {"uptime_s": 1},
                                  stopping=stopping, heartbeat_s=15, poll_s=0.001, clock=clock))
    assert out[0] == "event: scene_activated"
    assert "event: channel_change" not in out
    assert out.count("event: service_status") >= 1


def test_sse_stream_ends_as_soon_as_the_server_stops():
    import app

    q = queue.Queue()
    assert list(app._sse_stream(q, None, dict, stopping=lambda: True)) == []


def test_gunicorn_worker_wires_the_stop_check(monkeypatch):
    import app

    monkeypatch.setattr(app, "_stream_stop_check", [lambda: False])
    monkeypatch.setattr(app, "init_runtime", lambda: None)
    path = Path(app.__file__).with_name("gunicorn.conf.py")
    spec = importlib.util.spec_from_file_location("gunicorn_conf_under_test", path)
    conf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conf)

    class Worker:
        alive = True

    worker = Worker()
    conf.post_worker_init(worker)
    assert app._stream_stop_check[0]() is False
    worker.alive = False                    # gunicorn's SIGTERM handler
    assert app._stream_stop_check[0]() is True
