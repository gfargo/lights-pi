"""The hello extension's MCP side, loaded by mcp-server/server.py from the
``lightspi.mcp`` entry-point group. It runs in the MCP server's process and
reaches the extension's route over HTTP, like every other tool."""


def register(mcp, control):
    @mcp.tool()
    def hello_ping() -> dict:
        """Ask the hello example extension for its greeting and the scene count."""
        return control.get("/api/ext/hello/ping")
