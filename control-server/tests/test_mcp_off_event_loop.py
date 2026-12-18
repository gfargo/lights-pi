"""MCP tools don't hold up each other (#467).

FastMCP runs a plain function on its event loop, and every tool waits on the
control server, so a long fade used to keep a blackout from even being sent.
"""
import asyncio
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "mcp-server"))
import server as mcp_server  # noqa: E402


class SlowFades:
    """Stands in for the HTTP client: a fade takes a while, the rest answer at once."""

    def __init__(self, fade_seconds=0.6):
        self.fade_seconds = fade_seconds
        self.threads = set()

    def request(self, method, path, json=None, params=None, timeout=None):
        self.threads.add(threading.current_thread())
        if (json or {}).get("action") == "fade":
            time.sleep(self.fade_seconds)
        return httpx.Response(200, json={"success": True, "path": path})


def test_a_fast_tool_returns_while_a_slow_one_is_waiting(monkeypatch):
    client = SlowFades()
    monkeypatch.setattr(mcp_server, "_http", lambda: client)
    done = []

    async def call(name, arguments):
        await mcp_server.mcp.call_tool(name, arguments)
        done.append(name)

    async def both():
        loop_thread = threading.current_thread()
        ticks = []

        async def tick():       # the loop itself stays free too
            for _ in range(5):
                await asyncio.sleep(0.05)
                ticks.append(time.monotonic())

        started = time.monotonic()
        await asyncio.gather(call("fade", {"target": "0", "duration": "1"}),
                             call("blackout", {}), tick())
        return loop_thread, started, ticks

    import gc  # PROBE (temporary): what stalls the loop on CI
    pauses, t0 = [], [0.0]

    def gc_cb(phase, info):
        if phase == "start":
            t0[0] = time.perf_counter()
        else:
            pauses.append((info["generation"], round(time.perf_counter() - t0[0], 3), info["collected"]))
    gc.callbacks.append(gc_cb)
    try:
        loop_thread, started, ticks = asyncio.run(both())
    finally:
        gc.callbacks.remove(gc_cb)
    assert done == ["blackout", "fade"]
    assert loop_thread not in client.threads
    assert ticks[-1] - started < client.fade_seconds, (    # ticked during the fade
        f"PROBE gc={pauses} ticks={[round(t - started, 3) for t in ticks]} threads={threading.active_count()}")


def test_tools_are_listed_as_they_were_written():
    """Same name, description and input schema as plain FastMCP gives them."""
    async def listed(server):
        return {t.name: t for t in await server.list_tools()}

    ours = asyncio.run(listed(mcp_server.mcp))
    plain = FastMCP(name="plain")
    for name in ours:
        plain.tool()(getattr(mcp_server, name))
    theirs = asyncio.run(listed(plain))
    assert len(theirs) == len(ours) > 90
    for name, tool in theirs.items():
        assert ours[name].description == tool.description
        assert ours[name].inputSchema == tool.inputSchema
        assert ours[name].outputSchema == tool.outputSchema


def test_the_module_keeps_the_plain_functions(monkeypatch):
    """mcp_tools.py is generated from them and the tests call them directly."""
    monkeypatch.setattr(mcp_server, "_http", lambda: SlowFades(0))
    assert not asyncio.iscoroutinefunction(mcp_server.blackout)
    assert mcp_server.blackout()["success"] is True


class Failing:
    def __init__(self, error):
        self.error = error

    def request(self, method, path, **kwargs):
        raise self.error


@pytest.mark.parametrize("call", [
    lambda: mcp_server._get("/api/status"),
    lambda: mcp_server._post("/api/blackout"),
    lambda: mcp_server._patch("/api/scenes/1", {"name": "x"}),
    lambda: mcp_server._delete("/api/scenes/1"),
])
class TestNoAnswerIsAResult:
    def test_a_timeout_says_to_check_first(self, monkeypatch, call):
        monkeypatch.setattr(mcp_server, "_http", lambda: Failing(httpx.ReadTimeout("slow")))
        out = call()
        assert out["success"] is False and out["timed_out"] is True and "get_status" in out["error"]

    def test_a_refused_connection_says_nothing_changed(self, monkeypatch, call):
        monkeypatch.setattr(mcp_server, "_http", lambda: Failing(httpx.ConnectError("refused")))
        out = call()
        assert out["success"] is False and out["unreachable"] is True
        assert "Nothing was changed" in out["error"] and "timed_out" not in out

    def test_a_broken_connection_says_to_check_first(self, monkeypatch, call):
        monkeypatch.setattr(mcp_server, "_http", lambda: Failing(httpx.RemoteProtocolError("gone")))
        out = call()
        assert out["success"] is False and out["timed_out"] is True and "get_status" in out["error"]


def test_delete_sends_a_body_only_when_given(monkeypatch):
    sent = []

    class Client:
        def request(self, method, path, **kwargs):
            sent.append(kwargs)
            return httpx.Response(200, json={"success": True})

    monkeypatch.setattr(mcp_server, "_http", lambda: Client())
    mcp_server._delete("/api/x")
    mcp_server._delete("/api/x", {"fixtures": [1]})
    assert "json" not in sent[0] and sent[1]["json"] == {"fixtures": [1]}
