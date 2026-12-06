"""The Audio tab's live updates come over /api/events?filter=audio (SSE).

The page used to load /socket.io/socket.io.js, which the server never served
(400), so the meter, tempo and hits never moved."""
import json


def _sse(chunk) -> tuple:
    text = chunk.decode() if isinstance(chunk, bytes) else chunk
    lines = dict(line.split(": ", 1) for line in text.strip().splitlines() if ": " in line and not line.startswith(":"))
    return lines.get("event"), json.loads(lines["data"]) if "data" in lines else None


def test_audio_stream_starts_with_the_engine_state(flask_client):
    client, _ = flask_client
    response = client.get("/api/events?filter=audio", buffered=False)
    stream = iter(response.response)
    try:
        assert next(stream).strip() in (b": connected", ": connected")
        event, data = _sse(next(stream))
        assert event == "audio_state"
        assert "enabled" in data and "sensitivity" in data and "error" in data
    finally:
        response.close()


def test_engine_events_reach_the_event_bus(flask_client):
    import app as app_module
    q = app_module.EVENT_BUS.subscribe()
    try:
        app_module._audio_socketio_subscriber({"type": "level", "level": 0.5, "bands": [0.1, 0.2, 0.3]})
        app_module._audio_socketio_subscriber({"type": "bpm", "bpm": 120.0})
        app_module._audio_socketio_subscriber({"type": "onset", "onset_ms": 5, "rms": 0.04, "kind": "kick"})
        app_module._audio_socketio_subscriber({"type": "unknown"})
        got = [q.get_nowait() for _ in range(q.qsize())]
    finally:
        app_module.EVENT_BUS.unsubscribe(q)
    assert [e["type"] for e in got] == ["audio_level", "audio_bpm", "audio_onset"]
    assert got[0]["data"]["bands"] == [0.1, 0.2, 0.3] and got[2]["data"]["kind"] == "kick"


def test_the_page_no_longer_loads_a_socket_io_client(flask_client):
    client, _ = flask_client
    html = client.get("/").get_data(as_text=True)
    assert "/socket.io/socket.io.js" not in html
    assert "/api/events?filter=audio" in html
