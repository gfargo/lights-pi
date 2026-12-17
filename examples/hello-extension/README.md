# hello-extension

The smallest working Lights Pi extension. It shows each part of the contract
in [docs/EXTENSIONS.md](../../docs/EXTENSIONS.md):

| Part | Where |
|---|---|
| A route, `GET /api/ext/hello/ping` | `lightspi_hello/__init__.py` |
| A UI tab, "Hello" | `lightspi_hello/static/panel.js` |
| A setting, `greeting` | Settings → Extensions |
| A cue editor field, "Greet on GO", stored in the cue's `ext` and read on GO | `lightspi_hello/__init__.py` |
| A connection, a trigger and an action | The Connections tab |
| A flag, `hello.ready` | `GET /api/extensions` → `flags` |
| An MCP tool, `hello_ping` | `lightspi_hello/mcp.py` |

## Try it locally

Install it into the same environment as the control server, then start the
server as usual:

```bash
pip install -e examples/hello-extension
cd control-server && MOCK_DMX=1 python app.py
```

Open the UI: a **Hello** tab appears after the built-in ones, and Settings
gains an **Extensions** panel. `curl localhost:5000/api/extensions` shows the
manifest. Uninstall it (`pip uninstall lightspi-hello-extension`) and the
page is exactly as before.

For the MCP tool, install it into the MCP server's environment too.

## On the Pi

```bash
~/control-server-venv/bin/pip install <path or wheel>
~/mcp-server-venv/bin/pip install <path or wheel>   # only for MCP tools
sudo systemctl restart lighting-control lighting-mcp
```

If an extension misbehaves, put `LIGHTS_EXTENSIONS=off` (or
`LIGHTS_EXTENSIONS_DISABLED=hello`) in `~/control-server/.env` and restart.
