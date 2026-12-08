"""A minimal Lights Pi extension (docs/EXTENSIONS.md).

Adds:
- GET /api/ext/hello/ping: the greeting setting, and how many scenes the
  workspace has (read through the core's own API with ctx.call_core);
- a "Hello" tab whose content static/panel.js mounts;
- one setting ("greeting"), edited in Settings → Extensions;
- one flag ("hello.ready") the page can read.

The MCP tool is in mcp.py, loaded by the MCP server process.
"""

from pathlib import Path

from flask import Blueprint, jsonify, send_file

LIGHTS_API = 1

_STATIC = Path(__file__).parent / "static"


def register(ctx):
    """Called once at start-up. Only declare things here: no network, no
    long file reads, no threads (use ctx.add_service for those)."""
    # An extension that needs activation would check it here, or in a flag,
    # and decide what to register. The core never checks on its behalf.
    bp = Blueprint("hello", __name__)

    @bp.get("/ping")
    def ping():
        scenes = ctx.call_core("GET", "/api/scenes").get("scenes") or []
        return jsonify(greeting=ctx.settings()["greeting"], scenes=len(scenes), extension=ctx.name)

    @bp.get("/panel.js")
    def panel_js():
        return send_file(_STATIC / "panel.js", mimetype="text/javascript", max_age=0)

    ctx.add_blueprint(bp)
    ctx.add_panel("hello", "Hello", "panel.js", hint="Example extension panel")
    ctx.add_setting("greeting", label="Greeting", default="Hello",
                    help="What the Hello tab says.")
    ctx.add_flag("ready", True)
