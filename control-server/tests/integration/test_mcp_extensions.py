"""MCP tools from extensions: load_mcp_extensions() in mcp-server/server.py."""
import asyncio
import sys
from pathlib import Path

from mcp.server.fastmcp import FastMCP


class _EP:
    def __init__(self, name, obj=None, error=None):
        self.name, self._obj, self._error = name, obj, error

    def load(self):
        if self._error:
            raise self._error
        return self._obj


def _tool_names(server):
    return sorted(t.name for t in asyncio.run(server.list_tools()))


def _register_echo(mcp, control):
    @mcp.tool()
    def echo_ping() -> dict:
        """Echo."""
        return control.get("/api/ext/echo/ping")


def test_tools_are_added_and_failures_skipped(capsys):
    import server as mcp_module

    srv = FastMCP(name="t")
    results = mcp_module.load_mcp_extensions(
        entry_points=[_EP("broken", error=ImportError("no module")), _EP("echo", _register_echo),
                      _EP("raises", lambda mcp, control: 1 / 0)],
        env={}, server=srv)
    assert {r["name"]: r["status"] for r in results} == {"broken": "failed", "echo": "loaded", "raises": "failed"}
    assert _tool_names(srv) == ["echo_ping"]
    assert "extension broken failed" in capsys.readouterr().err


def test_off_and_disabled():
    import server as mcp_module

    srv = FastMCP(name="t")
    assert mcp_module.load_mcp_extensions([_EP("echo", _register_echo)], {"LIGHTS_EXTENSIONS": "off"}, srv) == []
    results = mcp_module.load_mcp_extensions([_EP("echo", _register_echo)],
                                             {"LIGHTS_EXTENSIONS_DISABLED": "echo"}, srv)
    assert results == [{"name": "echo", "status": "disabled"}]
    assert _tool_names(srv) == []


def test_control_helpers_reach_the_control_server(monkeypatch):
    import server as mcp_module

    calls = []
    monkeypatch.setattr(mcp_module, "_get", lambda path, params=None: calls.append(path) or {"ok": True})
    srv = FastMCP(name="t")
    mcp_module.load_mcp_extensions([_EP("echo", _register_echo)], {}, srv)
    asyncio.run(srv.call_tool("echo_ping", {}))
    assert calls == ["/api/ext/echo/ping"]


def test_example_extension_mcp_side(monkeypatch):
    import server as mcp_module

    example = Path(__file__).resolve().parents[3] / "examples" / "hello-extension"
    monkeypatch.syspath_prepend(str(example))
    sys.modules.pop("lightspi_hello.mcp", None)
    from lightspi_hello import mcp as hello_mcp

    srv = FastMCP(name="t")
    mcp_module.load_mcp_extensions([_EP("hello", hello_mcp.register)], {}, srv)
    assert _tool_names(srv) == ["hello_ping"]
