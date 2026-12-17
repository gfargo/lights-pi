"""A minimal Lights Pi extension (docs/EXTENSIONS.md).

Adds:
- GET /api/ext/hello/ping: the greeting setting, and how many scenes the
  workspace has (read through the core's own API with ctx.call_core);
- a "Hello" tab whose content static/panel.js mounts;
- one setting ("greeting"), edited in Settings → Extensions;
- one flag ("hello.ready") the page can read;
- a pre-show check line, a Socket.IO event ("ext.hello.greet") and a cue
  editor field ("Greet on GO"), on servers that have those hooks;
- a connection, a trigger and an action on the Connections page.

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
    door = {"connection": None}     # set below, on a server that has the hook

    def greet(name):
        """Say the greeting, and note it where the Connections page shows it."""
        text = f"{ctx.settings()['greeting']}, {name}"
        if door["connection"] is not None:
            door["connection"].sent(text)
            ctx.fire_trigger("greeted", name=name)
        return text

    @bp.get("/ping")
    def ping():
        scenes = ctx.call_core("GET", "/api/scenes").get("scenes") or []
        if door["connection"] is not None:
            door["connection"].received("ping", note=f"{len(scenes)} scenes")
        return jsonify(greeting=ctx.settings()["greeting"], scenes=len(scenes), extension=ctx.name)

    @bp.get("/panel.js")
    def panel_js():
        return send_file(_STATIC / "panel.js", mimetype="text/javascript", max_age=0)

    @bp.get("/names")
    def names():
        return jsonify(options=["Sam", "Alex"])

    ctx.add_blueprint(bp)
    ctx.add_panel("hello", "Hello", "panel.js", hint="Example extension panel")
    ctx.add_setting("greeting", label="Greeting", default="Hello",
                    help="What the Hello tab says.")
    ctx.add_flag("ready", True)

    # Newer hooks: check for them so the extension still loads on an older
    # server (docs/EXTENSIONS.md#older-servers).
    if hasattr(ctx, "add_preshow_check"):
        def greeting_set():
            greeting = ctx.settings()["greeting"].strip()
            return ("ok", f"Says {greeting!r}") if greeting else ("warn", "The greeting is empty")
        ctx.add_preshow_check(greeting_set, label="Hello")
    if hasattr(ctx, "add_socket_handler"):
        # socket.emit('ext.hello.greet', {name: 'Sam'}, ack => ...) from a page.
        ctx.add_socket_handler("greet", lambda data: {
            "greeting": greet(str((data or {}).get("name") or "there"))})
    if hasattr(ctx, "add_connection"):
        # A card on the Connections page. A real one would talk to an app or a
        # device from a service, and answer its status from what that knows.
        door["connection"] = ctx.add_connection(
            "door", "Hello", settings=["greeting"],
            status=lambda: ("connected", f"Says {ctx.settings()['greeting']!r}"))
        name = [{"id": "name", "label": "Name", "type": "text"}]
        ctx.add_trigger("greeted", "Someone was greeted", params=name, connection="door")
        ctx.add_action("greet", "Greet someone", params=name, connection="door",
                       run=lambda values: greet(values.get("name") or "there"))
    if hasattr(ctx, "add_cue_field"):
        # Each cue gets a "Greet on GO" choice. The pick is stored in the cue
        # as ext["hello"]["name"] and comes back with the cue_stack event.
        ctx.add_cue_field("name", "Greet on GO", type="choice", options="names", short="Hello")
        greeted = {"fired": 0}

        def on_stack(event_type, data):
            if not data["active"] or data["fired"] == greeted["fired"]:
                return
            greeted["fired"] = data["fired"]
            own = ((data["current"] or {}).get("ext") or {}).get(ctx.name)
            if isinstance(own, dict) and own.get("name"):
                ctx.log.info("hello_cue", greeting=f"{ctx.settings()['greeting']}, {own['name']}")

        ctx.on_event("cue_stack", on_stack)
