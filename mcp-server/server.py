#!/usr/bin/env python3
"""
QLC+ Lighting MCP Server

Exposes the Flask control-server REST API as MCP tools so LLM agents
(Claude Desktop, ChatGPT, Cursor, custom clients) can drive the studio
lights via the Model Context Protocol.

Transport: Streamable HTTP (default at http://<host>:5001/mcp, all interfaces)
Backend:   http://localhost:5000  (the control-server Flask app)

Tools are thin wrappers around REST endpoints — the Flask app owns the
persistent QLC+ WebSocket and remains the single writer.
"""

import functools
import hmac
import inspect
import ipaddress
import os
import re
import sys
from typing import Any
from urllib.parse import quote

import anyio.to_thread
import httpx
from mcp.server.fastmcp import FastMCP
from starlette.responses import JSONResponse

CONTROL_URL = os.getenv("CONTROL_URL", "http://localhost:5000").rstrip("/")
# Empty host = every interface, IPv4 and IPv6 (uvicorn/asyncio opens one
# socket per family). "0.0.0.0" is IPv4-only and "::" is IPv6-only under
# asyncio, and lights.local resolves to both kinds of address.
MCP_HOST = os.getenv("MCP_HOST", "")
MCP_PORT = int(os.getenv("MCP_PORT", "5001"))
MCP_PATH = os.getenv("MCP_PATH", "/mcp")

# Bearer token gate — disabled when unset (LAN-only deployments).
# LIGHTS_PASSWORD is the primary source (same shared secret as the control
# server's web login, issue #25); MCP_BEARER_TOKEN is kept as a fallback so
# existing MCP-only installs that never set LIGHTS_PASSWORD keep working.
MCP_BEARER_TOKEN = (
    os.getenv("LIGHTS_PASSWORD", "").strip()
    or os.getenv("MCP_BEARER_TOKEN", "").strip()
    or None
)

HTTP_TIMEOUT = float(os.getenv("MCP_HTTP_TIMEOUT", "30"))



class _OffLoopFastMCP(FastMCP):
    """FastMCP whose plain (non-async) tools run in a worker thread.

    FastMCP calls a plain function right on the server's event loop. Every
    tool here waits on an HTTP call to the control server, so one slow call
    (a 60 s fade, a song being attached) held up every other tool, new
    session and ping until it returned: a blackout asked for meanwhile wasn't
    even sent (#467). The function itself stays as written and is returned
    unchanged, for the tests and for control-server/mcp_tools.py, which is
    generated from the tool bodies."""

    def tool(self, *args, **kwargs):
        register = super().tool(*args, **kwargs)

        def decorate(fn):
            if inspect.iscoroutinefunction(fn):
                return register(fn)

            @functools.wraps(fn)        # keeps the name, docstring and signature
            async def off_loop(*a, **kw):
                return await anyio.to_thread.run_sync(functools.partial(fn, *a, **kw))

            register(off_loop)
            return fn

        return decorate


mcp = _OffLoopFastMCP(
    name="qlc-lights",
    instructions=(
        "Control the Riversway studio lights via QLC+. Use list_fixtures, "
        "list_groups, and list_scenes to discover what's available before "
        "issuing commands. Prefer activate_scene or apply_template for known "
        "looks; use adjust_color / adjust_brightness for fine-tuning; use "
        "generate_scene only when no existing scene fits the request."
    ),
    host=MCP_HOST,
    port=MCP_PORT,
    streamable_http_path=MCP_PATH,
)

# Outbound auth to the control server (#171). When LIGHTS_PASSWORD is set the
# Flask app gates every /api route, and accepts the same shared secret as a
# bearer token. Only LIGHTS_PASSWORD is used here: MCP_BEARER_TOKEN guards
# /mcp itself and is not something the control server knows.
CONTROL_PASSWORD = os.getenv("LIGHTS_PASSWORD", "").strip() or None

_client: httpx.Client | None = None


def _control_headers(password: str | None = None) -> dict[str, str]:
    """Headers every call to the control server carries."""
    password = CONTROL_PASSWORD if password is None else password
    return {"Authorization": f"Bearer {password}"} if password else {}


def _http() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(base_url=CONTROL_URL, timeout=HTTP_TIMEOUT,
                               headers=_control_headers())
    return _client


def _q(name: Any) -> str:
    """URL-quote a name (scene, group, cue list, palette...) for one path
    segment, so '?' or '#' in it can't break the route (#172). A '/' still
    arrives decoded; the scene and chase routes take the rest of the path as
    the name for that reason (#469)."""
    return quote(str(name), safe="")


def _result(r: httpx.Response) -> dict[str, Any]:
    """Turn a control-server response into a tool result. Error bodies are
    surfaced (Flask's "Scene not found: X") rather than raised, so the LLM
    sees the explanation instead of a generic HTTP error."""
    try:
        body = r.json()
    except Exception:
        body = None
    if r.status_code >= 400:
        if isinstance(body, dict):
            return {"success": False, "status_code": r.status_code, **body}
        return {"success": False, "status_code": r.status_code, "error": r.text}
    if isinstance(body, dict):
        return body
    return {"success": True, "status_code": r.status_code, "result": body}


def _send(method: str, path: str, wait: float = HTTP_TIMEOUT, **kwargs) -> dict[str, Any]:
    """One request to the control server, as a tool result. A request that
    got no answer is a result too, not an exception: FastMCP would report
    that as "Error executing tool", which says nothing about what to do."""
    try:
        return _result(_http().request(method, path, timeout=wait, **kwargs))
    except httpx.ConnectError as err:
        # Nothing was sent, so nothing happened.
        return {
            "success": False,
            "unreachable": True,
            "error": (f"Can't reach the control server at {CONTROL_URL} ({err}). Nothing was "
                      "changed. Is lighting-control running?"),
        }
    except httpx.TimeoutException:
        # The control server keeps working after we stop waiting, so a retry
        # would do the thing twice (a second scene, a fade started again).
        return {
            "success": False,
            "timed_out": True,
            "error": (f"No answer from the control server after {wait:g}s. It may still be "
                      "working on this: check get_status before trying again."),
        }
    except httpx.TransportError as err:
        # The connection broke part-way: the request may have been acted on.
        return {
            "success": False,
            "timed_out": True,
            "error": (f"The connection to the control server broke ({type(err).__name__}: {err}). "
                      "It may have acted on this: check get_status before trying again."),
        }


def _get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return _send("GET", path, params=params)


def _post(path: str, payload: dict[str, Any] | None = None,
          timeout: float | None = None) -> dict[str, Any]:
    """``timeout`` lengthens the wait for slow calls (a song decoding on the Pi)."""
    wait = max(timeout or 0, HTTP_TIMEOUT, _action_timeout(path, payload))
    return _send("POST", path, wait, json=payload or {})


def _fade_timeout(duration) -> float:
    """How long to wait for a fade of *duration* seconds: the fade (the
    server caps it at 10 minutes) plus room to answer."""
    try:
        seconds = float(duration)
    except (TypeError, ValueError):
        seconds = 3.0
    if seconds != seconds:      # NaN
        seconds = 3.0
    return min(600.0, max(0.0, seconds)) + 15.0


def _generate_timeout(groups) -> float:
    """The server gives the AI up to 60 s for each group's scene."""
    return 60.0 * max(1, len(groups or [])) + 30.0


def _action_timeout(path: str, payload) -> float:
    """How long an /api/action call may take on the server, for the actions
    that outlast the default wait (0 for the rest). Worked out here, not in
    the tools: the Chat agent runs the tools' own code with another transport
    (control-server/mcp_tools.py is generated from them)."""
    if path != "/api/action" or not isinstance(payload, dict):
        return 0.0
    action = payload.get("action")
    if action == "fade":
        return _fade_timeout((payload.get("parameters") or {}).get("duration"))
    if action == "generate_scene":
        return _generate_timeout(payload.get("groups"))
    return 0.0


def _patch(path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return _send("PATCH", path, json=payload or {})


def _delete(path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    # Group fixture removal sends a body; the rest send none.
    return _send("DELETE", path, **({} if payload is None else {"json": payload}))


# ---------------------------------------------------------------------------
# Discovery tools — read-only, safe to call freely
# ---------------------------------------------------------------------------

@mcp.tool()
def get_status() -> dict:
    """Return overall system health: AI provider, QLC+ service, workspace, WebSocket.

    `output.mode` is "preview" when DMX output is off: commands work but no light changes.
    """
    return _get("/api/status")


@mcp.tool()
def list_fixtures() -> dict:
    """List every fixture in the loaded workspace with channel metadata.

    Each fixture has: id, name, manufacturer, model, mode, universe, address,
    channels, and channel_info (per-channel role/preset/colour from .qxf).
    """
    return _get("/api/fixtures")


@mcp.tool()
def get_fixture_channels(fixture_id: int) -> dict:
    """Return resolved per-channel info (offset, name, role, colour) for a single fixture."""
    return _get(f"/api/fixture_channels/{int(fixture_id)}")


@mcp.tool()
def list_groups() -> dict:
    """List fixture groups (named subsets of fixtures used to target a subset of lights)."""
    return _get("/api/groups")


@mcp.tool()
def list_scenes() -> dict:
    """List saved scene functions in the workspace (id, name, path, fixture_values count)."""
    return _get("/api/scenes")


@mcp.tool()
def list_templates() -> dict:
    """List built-in lighting templates (party, ambient, youtube-studio, spotlight, etc)."""
    return _get("/api/templates")


@mcp.tool()
def get_channel_values() -> dict:
    """Return the current live DMX channel values from QLC+ as a {channel: value} map."""
    return _get("/api/channel_values")


# ---------------------------------------------------------------------------
# Workspace tools — list, switch, create, and delete .qxw workspaces
# ---------------------------------------------------------------------------

@mcp.tool()
def list_workspaces() -> dict:
    """List all .qxw workspace files available on the Pi, with the active one flagged."""
    return _get("/api/workspaces")


@mcp.tool()
def get_current_workspace() -> dict:
    """Return the name and path of the currently active workspace."""
    return _get("/api/workspaces/current")


@mcp.tool()
def load_workspace(name: str) -> dict:
    """Switch the active workspace. Only do this when the user asked for it.

    Restarts QLC+: the lights blink or drop out for a few seconds and the
    new workspace's fixtures, scenes and groups replace the current ones.
    Don't call it during a show. Copies the named .qxw to default.qxw,
    updates the pointer and busts the scene-swatch cache (or returns
    needs_manual_restart when the sudoers config is absent).

    Args:
        name: Workspace stem or filename (e.g. 'venue-a' or 'venue-a.qxw').
    """
    safe = name if name.endswith(".qxw") else name + ".qxw"
    return _post(f"/api/workspaces/{_q(safe)}/load")


@mcp.tool()
def create_workspace(name: str, copy_from: str | None = None) -> dict:
    """Create a new workspace (empty skeleton or copied from an existing one).

    Args:
        name:      New workspace name (stem or .qxw filename).
        copy_from: Optional existing workspace to copy from.
    """
    payload: dict[str, Any] = {"name": name}
    if copy_from:
        payload["copy_from"] = copy_from
    return _post("/api/workspaces", payload)


@mcp.tool()
def delete_workspace(name: str) -> dict:
    """Delete a workspace file permanently: its scenes, chases and fixtures
    go with it and there is no undo. Only do this when the user asked for it.
    Refuses to delete the currently active workspace.

    Args:
        name: Workspace stem or filename (e.g. 'old-venue' or 'old-venue.qxw').
    """
    safe = name if name.endswith(".qxw") else name + ".qxw"
    return _delete(f"/api/workspaces/{_q(safe)}")


# ---------------------------------------------------------------------------
# Action tools — write operations that change the lights
# ---------------------------------------------------------------------------

@mcp.tool()
def activate_scene(scene: str, fade: str | None = None) -> dict:
    """Apply an existing saved scene. Accepts scene name or numeric ID.

    fade crossfades from the current look ("3s", "0:02" or milliseconds);
    "0" snaps. Without it the scene's own fade-in time (set in QLC+ or with
    the Scenes tab's Fade-in time) is used."""
    return _post(f"/api/scenes/{_q(scene)}/activate", {"fade": fade} if fade not in (None, "") else {})


@mcp.tool()
def apply_template(template: str, groups: list[str] | None = None) -> dict:
    """Apply a built-in template (e.g. 'party', 'ambient', 'youtube-studio').

    Args:
        template: Name from list_templates().
        groups:   Optional list of group names to target. Omit to apply to all fixtures.
    """
    return _post("/api/action", {
        "action": "apply_template",
        "parameters": {"template": template},
        "groups": groups,
    })


@mcp.tool()
def adjust_brightness(value: str, groups: list[str] | None = None) -> dict:
    """Set or nudge overall brightness on the master/dimmer/intensity channels.

    Args:
        value:  Absolute 0-255, percentage like '75%', or relative like '+30' / '-20'.
        groups: Optional list of group names to target. Omit for all fixtures.
    """
    return _post("/api/action", {
        "action": "adjust_brightness",
        "parameters": {"value": value},
        "groups": groups,
    })


@mcp.tool()
def adjust_color(
    color: str,
    intensity: str | None = None,
    groups: list[str] | None = None,
) -> dict:
    """Set the color of the lights.

    Args:
        color:     One of red, green, blue, purple, magenta, cyan, white, cool,
                   warm, amber. Maps to per-fixture RGBA/WWA channels via presets.
        intensity: Optional absolute 0-255, percentage like '75%', or relative
                   like '+30' / '-20'. Defaults to full intensity.
        groups:    Optional list of group names to target. Omit for all fixtures.
    """
    return _post("/api/action", {
        "action": "adjust_color",
        "parameters": {"color": color, "intensity": intensity or "255"},
        "groups": groups,
    })


# ---------------------------------------------------------------------------
# Cue lists — audio-synced show programming (issue #8)
# ---------------------------------------------------------------------------
#
# A cue list is the QLab / ETC Ion "cue stack" model: an ordered list of
# cues, each with an absolute timestamp relative to GO. Press GO and the
# server fires each cue at its time. Sync-mode only — the user runs their
# audio in OBS / Logic / etc. and presses GO at the same moment.

@mcp.tool()
def list_cue_lists() -> dict:
    """List every saved cue list with runtime status (whether it's currently playing)."""
    return _get("/api/cue_lists")


@mcp.tool()
def describe_cue_list(cue_list: str) -> dict:
    """Return a single cue list's full definition plus runtime status.

    Includes each cue's timestamp (in human-readable form like "0:32.500"
    and as raw at_ms), its action, parameters, and target groups.

    Accepts the cue list's numeric ID or case-insensitive name.

    "audio" says whether a song is attached, its name and duration, and
    what the Pi holds of it ("on_pi"): song_and_waveform (the virtual rig
    plays it and the timeline draws it), waveform_only (drawn, silent),
    song_only, or none. "offset_ms" / "starts_at" is where the song comes
    in on the timeline (0 = with the first moment); cues before it run
    with no music. Song time = cue time minus offset_ms.
    """
    return _get(f"/api/cue_lists/{_q(cue_list)}")


@mcp.tool()
def get_active_cue_lists() -> dict:
    """List only cue lists currently playing, with elapsed time and cues
    fired so far. Empty list if nothing is running."""
    return _get("/api/cue_lists/active")


@mcp.tool()
def create_cue_list(
    name: str,
    cues: list[dict],
    description: str | None = None,
) -> dict:
    """Create a new cue list.

    Each cue is a dict with a timestamp and an action specification:

      Timestamp (use one):
        "at_ms":  32500
        "at":     "0:32.500"  or  "32s"  or  "32500ms"  or  "1:23:45"

      Action (use one):
        "scene":  "Chorus"                      # → activate_scene
        "chase":  "Sunset"                      # → start_chase
        "action": "strobe",  "parameters": {...}    # any execute_lighting_action
        "action": "blackout"                    # no parameters
        "action": "start_effect", "parameters": {"effect": "Sea drift"}
        "action": "stop_effect",  "parameters": {"effect": "Sea drift", "fade": "3s"}
                                                # no effect: stop all; fade optional
        "action": "apply_palette", "parameters": {"palette": "Warm wash", "fade": "2s"}
        "action": "audio_react", "parameters": {"effect": "flash", "react_to": "kick",
                                                "decay_ms": 150, "groups": ["Pars"]}
                                                # same settings as enable_audio_react;
                                                # add "decay_style": "vibrate" (optional
                                                # "vibrate_hz", "strobe") so hits shimmer
        "action": "audio_react_stop"            # stop it and put the look underneath back

      Optional:
        "groups": ["key-lights"]                # restrict to these groups
        "note":   "on the guitar solo"          # shown in Show mode (200 chars max)

    Example — 30-second YouTube intro:

      create_cue_list(
        name="YouTube Intro",
        description="30s series intro",
        cues=[
          {"at": "0:00",     "scene": "Daylight"},
          {"at": "0:08",     "chase": "Sunset"},
          {"at": "0:15.500", "scene": "Warm"},
          {"at": "0:22",     "action": "strobe",   "parameters": {"rate": 8}},
          {"at": "0:24",     "action": "strobe",   "parameters": {"rate": "off"}},
          {"at": "0:28",     "action": "fade",     "parameters": {"target": "0", "duration": "2"}},
          {"at": "0:30",     "action": "blackout"},
        ],
      )

    Scene and chase references are validated against the workspace at
    creation time — broken refs cause the whole create to fail with a
    structured list of which cues are bad.
    """
    return _post("/api/cue_lists", {
        "name": name,
        "description": description or "",
        "cues": cues,
    })


@mcp.tool()
def update_cue_list(
    cue_list: str,
    new_name: str | None = None,
    description: str | None = None,
    cues: list[dict] | None = None,
    song_starts_at: str | int | None = None,
) -> dict:
    """Update a cue list — rename, change description, replace cues entirely,
    or move where its song starts.

    The cues array, if provided, REPLACES the existing one. To add or
    remove individual cues, read the current cues via describe_cue_list,
    modify the list, then pass the modified array here.

    song_starts_at puts the attached song later on the timeline, so cues
    before it are a lead-in on the lights with no music: "0:10", "10s" or
    milliseconds; 0 starts the song with the timeline again. Cue times
    stay timeline times (they don't move). describe_cue_list shows it as
    audio.offset_ms / audio.starts_at.

    Args:
        cue_list:       Current name or numeric ID.
        new_name:       Optional new name.
        description:    Optional new description.
        cues:           Optional replacement cue array.
        song_starts_at: Optional: where the song comes in (0 to 10 minutes).
    """
    payload: dict[str, Any] = {}
    if new_name is not None:
        payload["name"] = new_name
    if description is not None:
        payload["description"] = description
    if cues is not None:
        payload["cues"] = cues
    if song_starts_at is not None:
        payload["audio_offset_ms"] = song_starts_at
    return _patch(f"/api/cue_lists/{_q(cue_list)}", payload)


@mcp.tool()
def suggest_cue_edit(cue_list: str, cue: int, prompt: str, source: str = "any",
                     song: dict | None = None) -> dict:
    """Ask the AI to change one cue of a cue list: "colder and sudden",
    "a slow red pulse", "fade in over the build". It picks an existing
    scene, palette, effect or chase, or makes a palette or effect, and
    returns the proposed cue with what changed. Nothing is saved to the
    cue list and nothing reaches the rig: apply it with update_cue_list.

    Args:
        cue_list: Name or numeric ID.
        cue:      The cue's number in time order, from 1.
        prompt:   What the cue should do instead.
        source:   "existing" (only what's in the library), "new" (make a
                  palette or effect for it), "any" (the AI decides) or
                  "tweak": keep the cue and propose new levels for the
                  palette or scene it uses. A tweak returns "values" (the
                  look's whole {channel: level}) and "level_changes";
                  save a palette's with update_palette(values=...).
        song:     Optional {"tempo_bpm", "section", "moments": [{"kind",
                  "at_ms", "what"}]} describing the music around the cue.
    """
    payload: dict[str, Any] = {"prompt": prompt, "source": source}
    if song:
        payload["song"] = song
    return _post(f"/api/cue_lists/{_q(cue_list)}/cues/{int(cue) - 1}/suggest_edit", payload, timeout=300)


@mcp.tool()
def delete_cue_list(cue_list: str) -> dict:
    """Delete a cue list permanently. Stops playback first if it's running."""
    return _delete(f"/api/cue_lists/{_q(cue_list)}")


@mcp.tool()
def go_cue_list(cue_list: str, at: str | None = None, restart: bool = False) -> dict:
    """GO — start the cue list playing, from the top or from a point.
    Only when the user asked for it: during a show this starts a song's cues.

    ``at`` starts part-way through ("2:30", "150s" or milliseconds): the
    look for that moment is applied first, then later cues fire on time.
    The server doesn't play audio itself — start your audio source at the
    same point.

    A cue list that is already running is left alone: the call comes back
    with ``already_running`` and where the list has got to, so a call sent
    twice (a retry, a lost answer) can't start a song's cues again from the
    top. Pass ``restart=True`` only when the user wants it started again;
    use seek_cue_list to move a running list.
    """
    payload: dict = {"at": at} if at not in (None, "") else {}
    if not restart:
        payload["if_stopped"] = True
    return _post(f"/api/cue_lists/{_q(cue_list)}/go", payload)


@mcp.tool()
def pause_cue_list(cue_list: str) -> dict:
    """Pause a running cue list: the look and the elapsed time hold."""
    return _post(f"/api/cue_lists/{_q(cue_list)}/pause", {})


@mcp.tool()
def resume_cue_list(cue_list: str) -> dict:
    """Resume a paused cue list from where it stopped; the current cue's
    look is re-applied and later cues fire on time."""
    return _post(f"/api/cue_lists/{_q(cue_list)}/resume", {})


@mcp.tool()
def seek_cue_list(cue_list: str, at: str) -> dict:
    """Jump a running cue list to a time ("2:30", "150s" or ms), keeping it
    playing or paused. The look for that moment is applied at once."""
    return _post(f"/api/cue_lists/{_q(cue_list)}/seek", {"at": at})


@mcp.tool()
def stop_cue_list(cue_list: str) -> dict:
    """Stop a running cue list.

    Fixtures hold whatever state the last fired cue left them in —
    follow with blackout() or activate_scene() if you want a
    deterministic finish state.
    """
    return _post(f"/api/cue_lists/{_q(cue_list)}/stop", {})


@mcp.tool()
def attach_cue_list_audio(
    cue_list: str,
    file: str | None = None,
    data_base64: str | None = None,
    name: str | None = None,
) -> dict:
    """Attach a song to a cue list (timeline): the Pi stores the file and
    computes its waveform, so the timeline shows it and the virtual rig plays
    it along with the cues. Replaces any song attached before. The Pi never
    plays the song itself; nothing here touches the live lights.

    Give the song one of two ways:
      file:        a path on the Pi (under its home folder, /tmp, /media,
                   /mnt or /srv) or an http(s) URL the Pi downloads.
      data_base64: the file itself, base64-encoded; short clips only
                   (10 MB by default). Use file for full songs.

    WAV, MP3, AAC/M4A, FLAC, Ogg or WebM, recognised from the content, up to
    100 MB (CUE_AUDIO_MAX_MB). Formats other than WAV need ffmpeg on the Pi;
    without it the call says so. A long song takes a while to decode on a
    Pi 3 (roughly half a minute for 20 minutes of audio).

    Args:
        cue_list:    Name or numeric ID.
        file:        Path on the Pi, or an http:// / https:// URL.
        data_base64: The song's bytes in base64, instead of file.
        name:        Name to show for the song; defaults to the file's name.
    """
    payload: dict[str, Any] = {}
    if file:
        key = "url" if file.lower().startswith(("http://", "https://")) else "path"
        payload[key] = file
    if data_base64:
        payload["data_base64"] = data_base64
    if name:
        payload["name"] = name
    return _post(f"/api/cue_lists/{_q(cue_list)}/audio/attach", payload, timeout=900)


@mcp.tool()
def detach_cue_list_audio(cue_list: str, keep_waveform: bool = False) -> dict:
    """Remove a cue list's song: deletes the stored file and its waveform,
    and clears the song's name. The cues are untouched.

    keep_waveform=True deletes only the song file (to free space on the
    Pi): the timeline still draws the waveform, but the virtual rig plays
    silently.
    """
    if keep_waveform:
        return _delete(f"/api/cue_lists/{_q(cue_list)}/audio")
    return _delete(f"/api/cue_lists/{_q(cue_list)}/waveform")


@mcp.tool()
def list_songs() -> dict:
    """List the songs stored on the Pi: name, length, size, format, which
    timelines use each one and which saved snapshots recorded it. state is
    "in_use" (a timeline uses it), "kept" (only snapshots name it: restoring
    one puts it back) or "unused". Also how much space songs take and how
    much the SD card has left, and the music folder if one is set.
    """
    return _get("/api/songs")


@mcp.tool()
def use_stored_song(cue_list: str, song: str, name: str | None = None) -> dict:
    """Give a cue list (timeline) a song that is already stored on the Pi,
    without uploading it again: the file is shared, not copied. Replaces
    the timeline's song; the cues are untouched.

    Args:
        cue_list: Name or numeric ID.
        song:     The song's "file" or "sha256" from list_songs.
        name:     Name to show for the song; defaults to the library's.

    The waveform comes from another timeline using the same song, else the
    Pi decodes it (non-WAV songs need ffmpeg there).
    """
    payload: dict[str, Any] = {"song": song, "decode": True}
    if name:
        payload["name"] = name
    return _post(f"/api/cue_lists/{_q(cue_list)}/audio/library", payload, timeout=900)


@mcp.tool()
def delete_unused_songs(include_kept: bool = False) -> dict:
    """Free space on the Pi: delete every stored song no timeline uses and
    no saved snapshot recorded. include_kept=True also deletes songs only
    snapshots name (restoring those snapshots then can't bring the song
    back). Returns the files deleted and the bytes freed.
    """
    return _post("/api/songs/prune", {"kept": include_kept})


# ---------------------------------------------------------------------------
# Cue stacks (issue #140) — numbered cues fired by hand with GO, each with a fade
# ---------------------------------------------------------------------------

@mcp.tool()
def list_cue_stacks() -> dict:
    """List cue stacks, plus the active stack's position (current cue, next
    cue, any fade running)."""
    return _get("/api/cue_stacks")


@mcp.tool()
def describe_cue_stack(cue_stack: str) -> dict:
    """Every cue in a stack (number, label, note, look, fade/delay/follow
    times) and the current position. cue_stack is a name or numeric ID.
    A cue whose look is {"cue_list": id} runs that whole timeline on GO; it
    carries "timeline" (name, duration_ms, cue_count, song). While it runs,
    the state's "timeline" gives the timeline's progress (elapsed_ms,
    duration_ms, paused, ended)."""
    return _get(f"/api/cue_stacks/{_q(cue_stack)}")


@mcp.tool()
def create_cue_stack(name: str, cues: list[dict] | None = None, description: str = "") -> dict:
    """Create a cue stack: numbered cues the operator fires one at a time
    with GO, the way a theatre show runs.

    Each cue: {"number": 1, "label": "Preset", "note": "house open",
               "scene": "Daylight",          # or "look": {"values": {"1": 255}}
               "fade": "3s",                 # crossfade time (also fade_ms)
               "fade_out": "5s",             # optional: separate time for levels going down
               "delay": "0s",                # optional: wait after GO before fading
               "follow": "2s",               # optional: auto-GO the next cue this long after
               "effects_start": ["Sea drift"],   # optional: start saved effects on GO
               "effects_stop": ["Front wave"],   # optional: stop some, or "all"
               "audio_react": {"effect": "flash", "react_to": "kick", "decay_ms": 150,
                               "groups": ["Pars"]},  # optional: start audio react on GO
               "audio_react_stop": true}         # optional: stop audio react on GO
    "audio_react" takes the same settings as enable_audio_react (effect
    "flash", "amplitude" or "spectrum"; react_to, decay_ms, groups, bands;
    for flash also decay_style "smooth" or "vibrate", vibrate_hz and strobe)
    and turns the microphone on if it's off. The cue's look becomes the look the
    flash falls back to.
    Instead of "scene"/"look", "palette": "Warm wash" or "palettes": [...]
    layers saved palettes (read at GO time, so editing one updates the cue).
    "cue_list": "SW Review 1 Bedroom Scene" (a timeline's name or ID; also
    "timeline") makes a cue that runs that whole timeline from the top on GO,
    with its own timing, effects and song: a show becomes a running order of
    songs. Such a cue has no fade or delay of its own; "follow" counts from
    the end of the timeline ("0s" goes on to the next cue as soon as it ends,
    no follow waits for GO). The next GO, Back or release stops the timeline
    and the effects it started. To use a timeline's looks as plain cues
    instead, read them with describe_cue_list and give each as a "scene" or
    "palette" cue.
    Numbers can have decimals (2.5) to slot cues in between.
    Limits: name 80 characters, description 1000, a cue's label and note 200
    each. Longer text is refused, not cut.
    """
    payload: dict = {"name": name, "description": description}
    if cues is not None:
        payload["cues"] = cues
    return _post("/api/cue_stacks", payload)


@mcp.tool()
def update_cue_stack(cue_stack: str, cues: list[dict] | None = None, name: str | None = None,
                     description: str | None = None) -> dict:
    """Rename a cue stack or replace its whole cue array. To change one cue,
    read the cues with describe_cue_stack, edit, and send them all back
    (keep each cue's "id" so the live position survives renumbering).
    A cue's "ext" holds installed extensions' data, keyed by extension name:
    send it back as it is, or leave it out to keep it ({} clears it).
    Cues take the same forms as create_cue_stack, including "cue_list" for a
    cue that runs a whole timeline."""
    payload: dict = {}
    if cues is not None:
        payload["cues"] = cues
    if name is not None:
        payload["name"] = name
    if description is not None:
        payload["description"] = description
    return _patch(f"/api/cue_stacks/{_q(cue_stack)}", payload)


@mcp.tool()
def delete_cue_stack(cue_stack: str) -> dict:
    """Delete a cue stack (releases it first if it's the active one)."""
    return _delete(f"/api/cue_stacks/{_q(cue_stack)}")


@mcp.tool()
def record_cue(cue_stack: str, number: float | None = None, label: str = "", fade: str = "",
               note: str = "") -> dict:
    """Record what the rig is showing right now as a cue. Without a number it
    goes on the end; recording onto an existing number replaces its look and
    keeps its other settings. fade is like "3s" (default 3 s for new cues)."""
    payload: dict = {"label": label, "note": note}
    if number is not None:
        payload["number"] = number
    if fade:
        payload["fade"] = fade
    return _post(f"/api/cue_stacks/{_q(cue_stack)}/record", payload)


@mcp.tool()
def cue_stack_go(cue_stack: str, cue: str | None = None, from_cue: str | None = None) -> dict:
    """GO: fade to the next cue in the stack (the first one if it isn't
    running yet). Only when the user asked for it: this moves the show.
    Give cue (a number like "12" or a cue id) to jump straight
    to it instead. A GO during a fade starts the next fade from wherever the
    lights have got to. A cue that runs a timeline starts it from the top;
    jumping to the current timeline cue while its timeline is paused (after
    a blackout or a resume) carries it on instead.

    Pass from_cue when stepping a show that is running: the cue the stack is
    on now (its number or id, from describe_cue_stack or the last GO's
    state.current; "none" before the first cue). If the stack is no longer
    on that cue, nothing moves and the call comes back with status_code 409
    and the state, so a GO sent twice can't skip a cue. After an answer that
    timed out or failed, read the state before pressing again."""
    payload: dict = {}
    if cue not in (None, ""):
        payload["cue"] = cue
    if from_cue not in (None, ""):
        payload["from_cue"] = from_cue
    return _post(f"/api/cue_stacks/{_q(cue_stack)}/go", payload)


@mcp.tool()
def cue_stack_back(cue_stack: str, from_cue: str | None = None) -> dict:
    """Back: fade to the previous cue, using that cue's own fade time.
    Only when the user asked for it: this moves the show.

    Pass from_cue (the number or id of the cue the stack is on now) so a
    Back sent twice, or after someone else already pressed Back, is refused
    with status_code 409 and the state instead of going back two cues."""
    payload: dict = {}
    if from_cue not in (None, ""):
        payload["from_cue"] = from_cue
    return _post(f"/api/cue_stacks/{_q(cue_stack)}/back", payload)


@mcp.tool()
def cue_stack_release(cue_stack: str) -> dict:
    """Stop any fade or follow in progress and clear the stack's position.
    The lights stay as they are; follow with blackout() for dark."""
    return _post(f"/api/cue_stacks/{_q(cue_stack)}/release", {})


# ---------------------------------------------------------------------------
# Effects (issue #146): movement layered on top of the look
# ---------------------------------------------------------------------------

@mcp.tool()
def list_effects() -> dict:
    """Saved effects, which are running, and the tap and audio tempos."""
    return _get("/api/effects")


@mcp.tool()
def create_effect(name: str, type: str = "dimmer_wave", groups: list[str] | None = None,
                  bpm: float = 60, speed_mode: str = "bpm", beats: float = 4, size: float = 1.0,
                  spread: float | None = None, order: str = "stage", reverse: bool = False,
                  colors: list[str] | None = None, palettes: list[str] | None = None,
                  seconds_per_color: float | None = None, hold: float = 0.0,
                  each_fixture: str | None = None, fixtures: list[int] | None = None,
                  seed: int | None = None, width: float | None = None,
                  fade_in: str | None = None, fade_out: str | None = None,
                  start: bool = False) -> dict:
    """Save an effect that runs on top of the look.

    type: "dimmer_wave" (smooth dip), "dimmer_pulse" (flash and decay),
    "waterfall" (a band of light rolls across the fixtures in the colours
    underneath, fading up fast and trailing off; `width` 0.05-1 is the
    share of each cycle a fixture is lit, default 0.35; a fixture dark
    underneath stays dark, so fading the look out takes it out too),
    "rainbow", "two_color" (fade between two hex colours, e.g.
    ["#ff3000", "#0040ff"]) or "color_cycle" (crossfade slowly through
    2-16 colours in a loop: `colors` as hex, or `palettes` as colour
    palette names/ids). One cycle lasts `beats` beats at `bpm`;
    speed_mode "tap" or "audio" follows tap tempo or the audio BPM instead.
    For color_cycle, `beats` is per colour, or give `seconds_per_color`
    (0.5-3600) to run on time instead; `hold` 0-0.95 is the share of each
    step that holds the colour before fading on.
    size 0-1 is how deep it goes; spread 0 moves every fixture together,
    1 spreads one cycle across the line, in Stage-plan order left to right
    (order="fixtures" for fixture order). groups and/or fixtures (ids from
    list_fixtures) choose the fixtures; neither means every fixture.
    Spread defaults to 1, or 0 for a
    color_cycle. For a color_cycle, each_fixture is "together" (unison,
    the default), "chase" (the colours travel across the rig by spread) or
    "random" (every fixture loops through the same colours in its own
    shuffled order at its own pace, ±20%, so they drift and rarely line up;
    the shuffle is saved with the effect and kept until reshuffle_effect;
    pass seed to bring back a shuffle you liked). fade_in / fade_out
    (times like "2s") are the effect's own fades: a start or stop that
    gives no fade of its own (the Tools page buttons, a cue left blank,
    MIDI, OSC) crossfades from the look and back over this long.
    start=True runs it at once."""
    speed = {"mode": speed_mode, "bpm": bpm}
    if type == "color_cycle" and seconds_per_color is not None:
        speed = {"mode": "time", "bpm": bpm, "seconds": seconds_per_color}
    body = {"name": name, "type": type, "speed": speed,
            "beats": beats, "size": size, "order": order,
            "reverse": reverse, "start": start}
    if spread is not None:
        body["spread"] = spread
    if width is not None:
        body["width"] = width
    if fade_in is not None:
        body["fade_in"] = fade_in
    if fade_out is not None:
        body["fade_out"] = fade_out
    if type == "color_cycle":
        body["hold"] = hold
        if each_fixture:
            body["mode"] = each_fixture
            if each_fixture == "chase" and spread is None:
                body["spread"] = 1.0
    if groups:
        body["groups"] = groups
    if fixtures:
        body["fixtures"] = fixtures
    if seed is not None:
        body["seed"] = seed
    if colors:
        body["colors"] = colors
    if palettes:
        body["palettes"] = palettes
    return _post("/api/effects", body)


@mcp.tool()
def describe_effect(effect: str) -> dict:
    """One saved effect by name or id: every setting (type, fixtures, speed,
    colours or palettes, hold, mode, seed, its own fade_in_ms and
    fade_out_ms) and whether it's running."""
    return _get(f"/api/effects/{_q(effect)}")


@mcp.tool()
def update_effect(effect: str, name: str | None = None, type: str | None = None,
                  groups: list[str] | None = None, fixtures: list[int] | None = None,
                  bpm: float | None = None, speed_mode: str | None = None,
                  seconds_per_color: float | None = None, beats: float | None = None,
                  size: float | None = None, spread: float | None = None, order: str | None = None,
                  reverse: bool | None = None, colors: list[str] | None = None,
                  palettes: list[str] | None = None, hold: float | None = None,
                  each_fixture: str | None = None, seed: int | None = None,
                  width: float | None = None, fade_in: str | None = None,
                  fade_out: str | None = None) -> dict:
    """Change a saved effect; only the settings you pass change. A running
    effect picks the change up at once. Same settings as create_effect.
    groups=[] / fixtures=[] clear that selection (both empty: every fixture).
    For a color_cycle, palettes=[] switches back to `colors`, and
    seconds_per_color switches it to time-based speed (speed_mode "bpm",
    "tap" or "audio" switches it back to beats). fade_in / fade_out "0s"
    turn the effect's own fades off."""
    body: dict[str, Any] = {}
    for key, value in (("name", name), ("type", type), ("groups", groups), ("fixtures", fixtures),
                       ("beats", beats), ("size", size), ("spread", spread), ("order", order),
                       ("reverse", reverse), ("colors", colors), ("palettes", palettes),
                       ("hold", hold), ("mode", each_fixture), ("seed", seed), ("width", width),
                       ("fade_in", fade_in), ("fade_out", fade_out)):
        if value is not None:
            body[key] = value
    if bpm is not None or speed_mode is not None or seconds_per_color is not None:
        # "speed" is replaced whole, so start from the effect's current speed.
        current = _get(f"/api/effects/{_q(effect)}")
        if current.get("success") is False:
            return current
        speed = dict((current.get("effect") or {}).get("speed") or {"mode": "bpm", "bpm": 60})
        if bpm is not None:
            speed["bpm"] = bpm
        if seconds_per_color is not None:
            speed["seconds"] = seconds_per_color
            speed["mode"] = "time"
        if speed_mode is not None:
            speed["mode"] = speed_mode
        body["speed"] = speed
    if not body:
        return {"success": False, "error": "Nothing to change: pass at least one setting"}
    return _patch(f"/api/effects/{_q(effect)}", body)


@mcp.tool()
def reshuffle_effect(effect: str) -> dict:
    """Give a random-mode colour cycle a new shuffle: every fixture gets a
    new colour order, pace and starting point. Applies at once if it's
    running. The new seed is in the reply (pass it to update_effect later
    to bring this shuffle back)."""
    return _patch(f"/api/effects/{_q(effect)}", {"reshuffle": True})


@mcp.tool()
def tap_tempo() -> dict:
    """Tap tempo: call once on every beat (two or more taps set the BPM).
    Effects with speed_mode "tap" follow it."""
    return _post("/api/effects/tap", {})


@mcp.tool()
def start_effect(effect: str, fade: str | None = None) -> dict:
    """Start (or restart) a saved effect by name or id.

    fade ("2s", or ms) crossfades from what the lights show into the effect
    instead of switching at once; with none it uses the effect's own
    fade_in ("0s" switches at once). A restart of a running effect doesn't
    fade. In a cue list, give a start_effect cue "fade_ms" for the same."""
    return _post(f"/api/effects/{_q(effect)}/start", {"fade": fade} if fade not in (None, "") else {})


@mcp.tool()
def stop_effect(effect: str | None = None, fade: str | None = None) -> dict:
    """Stop one effect, or every effect when none is named. Its channels go
    back to the look underneath.

    fade ("2s", or ms) crossfades from the effect back to that look instead
    of switching at once; with none each effect uses its own fade_out ("0s"
    stops at once). In a cue list, give a stop_effect cue "fade_ms" for the
    same."""
    body = {"fade": fade} if fade not in (None, "") else {}
    return _post(f"/api/effects/{_q(effect)}/stop" if effect else "/api/effects/stop", body)


@mcp.tool()
def delete_effect(effect: str) -> dict:
    """Delete a saved effect (stops it first if it's running)."""
    return _delete(f"/api/effects/{_q(effect)}")


@mcp.tool()
def set_effect_speed(multiplier: str | float) -> dict:
    """Run every effect at a multiple of its own speed: 2 for double time,
    0.5 for half time. One of 0.25, 0.5, 1, 2 or 4 (1 is normal). Effects
    on tap or audio tempo change speed on the next beat. It isn't saved:
    a restart goes back to 1. list_effects shows the current multiplier
    as speed_multiplier."""
    return _post("/api/effects/speed", {"multiplier": multiplier})


# ---------------------------------------------------------------------------
# Flash: a momentary hit on top of whatever is running
# ---------------------------------------------------------------------------

@mcp.tool()
def flash(
    groups: list[str] | None = None,
    fixtures: list[int] | None = None,
    palette: str | None = None,
    level: str | int | None = None,
    solo: bool = False,
    seconds: float | None = 1,
    key: str | None = None,
) -> dict:
    """Flash groups, fixtures or a palette on top of the look, then let go.

    The scene, cue, effect or strobe underneath keeps running; when the
    flash ends each channel goes back to what it shows now. A group flash
    only ever brightens (a channel already above the flash level stays
    there); a palette flash replaces those channels with its own levels.
    A full blackout ends every flash.

    Args:
        groups:   Group names whose fixtures flash (their dimmer, or the
                  brightness channels of a plain RGB fixture).
        fixtures: Fixture ids to flash, as well as or instead of groups.
        palette:  A palette name or id to flash instead of groups.
        level:    Flash level for groups and fixtures: 0-255 or "50%".
                  Default full.
        solo:     Also hold every other fixture dark while it lasts.
        seconds:  How long the flash lasts, up to 60 (default 1). 0 or
                  null holds it until release_flash lets go of it.
        key:      A name for the flash: flashing the same key again
                  replaces the earlier one, and release_flash can let go
                  of it by key.

    Returns the hold id (for release_flash) and, when timed, release_in.
    """
    body: dict[str, Any] = {"solo": bool(solo)}
    if palette not in (None, ""):
        body["palette"] = palette
    if groups:
        body["groups"] = groups
    if fixtures:
        body["fixtures"] = fixtures
    if level not in (None, ""):
        body["level"] = level
    if seconds:
        body["seconds"] = seconds
    if key not in (None, ""):
        body["key"] = key
    return _post("/api/flash", body)


@mcp.tool()
def release_flash(hold: int | None = None, key: str | None = None) -> dict:
    """Let go of a held flash: by the hold id flash returned, or by its
    key. With neither, lets go of every flash, including ones held from
    the web page, OSC or MIDI. Each channel goes back to the look."""
    if hold is not None:
        return _post(f"/api/flash/{int(hold)}/release", {})
    if key not in (None, ""):
        return _post("/api/flash/release", {"key": key})
    return _post("/api/flash/release", {})


@mcp.tool()
def list_flashes() -> dict:
    """The flashes held right now, however they were pressed (web page,
    OSC, MIDI or the API): each one's id, owner, key and channels."""
    return _get("/api/flash")


# ---------------------------------------------------------------------------
# Palettes (issue #145): shared presets that cue stack cues refer to
# ---------------------------------------------------------------------------

@mcp.tool()
def list_palettes() -> dict:
    """Every palette (named colour, intensity or full-look preset) with its
    levels and the cue stack cues that use it."""
    return _get("/api/palettes")


@mcp.tool()
def create_palette(name: str, kind: str = "look", groups: list[str] | None = None,
                   fixtures: list[int] | None = None, values: dict | None = None,
                   note: str = "") -> dict:
    """Create a palette. kind: "color" (colour channels only), "intensity"
    (dimmer, or the colour channels on fixtures without one) or "look" (every
    channel). Without values it captures the live output on those fixtures
    (all fixtures if no groups/fixtures). Cue stack cues use it with
    {"palette": name} or look {"palettes": [name, ...]} (later ones win).
    name: up to 60 characters; note: up to 1000. Longer is refused, not cut.
    To make several from values at once, use create_palettes."""
    body: dict = {"name": name, "kind": kind}
    if groups:
        body["groups"] = groups
    if fixtures:
        body["fixtures"] = fixtures
    if values:
        body["values"] = values
    if note:
        body["note"] = note
    return _post("/api/palettes", body)


@mcp.tool()
def create_palettes(palettes: list[dict]) -> dict:
    """Create up to 200 palettes in one call, all or none.

    Each: {"name": "Act 1 blue", "kind": "look", "values": {"2": 40, "3": 0},
           "groups": ["front"], "fixtures": [1, 2], "note": ""}
    values ({absolute channel: level}) are required: a batch never captures
    the live output, so it doesn't touch the rig. Names must be new (up to 60
    characters), notes up to 1000. If any palette is invalid, nothing is
    saved and "errors" lists each problem by index.
    """
    return _post("/api/palettes/batch", {"palettes": palettes})


@mcp.tool()
def update_palette(palette: str, name: str | None = None, values: dict | None = None,
                   record: bool = False) -> dict:
    """Rename a palette, replace its values ({channel: level}), or with
    record=True re-capture it from the live output. Every cue using it plays
    the change on its next GO."""
    if record:
        result = _post(f"/api/palettes/{_q(palette)}/record", {})
        if not result.get("success") or (name is None and values is None):
            return result
        palette = str(result["palette"]["id"])
    body = {k: v for k, v in (("name", name), ("values", values)) if v is not None}
    return _patch(f"/api/palettes/{_q(palette)}", body) if body else _get(f"/api/palettes/{_q(palette)}")


@mcp.tool()
def apply_palette(palette: str) -> dict:
    """Put a palette's levels on the rig now."""
    return _post(f"/api/palettes/{_q(palette)}/apply", {})


@mcp.tool()
def delete_palette(palette: str, force: bool = False) -> dict:
    """Delete a palette. Refused while cues use it unless force=True (those
    cues then show it as missing)."""
    return _delete(f"/api/palettes/{_q(palette)}" + ("?force=1" if force else ""))


# ---------------------------------------------------------------------------
# Pre-show check and show snapshots (issue #143)
# ---------------------------------------------------------------------------

@mcp.tool()
def preshow_check() -> dict:
    """Is the rig ready for the show? Checks the DMX interface, the QLC+ link,
    the workspace, power (under-voltage), temperature, disk, services, Wi-Fi
    and the fixture walk. Returns "ready", a one-line "summary", "problems"
    (failures first, then warnings) and every check with its status."""
    report = _get("/api/preshow")
    # The page also gets every integrity finding and the system checks' details
    # to fill its panels; the "show_data" and other check lines already sum them up.
    if isinstance(report, dict):
        report.pop("integrity", None)
        report.pop("system", None)
    return report


@mcp.tool()
def record_fixture_walk(fixture_id: int, result: str | None) -> dict:
    """Record whether a fixture responded during the pre-show fixture walk:
    result "pass", "fail", or None to clear it. Flash the fixture first with
    identify_fixture so someone can see it."""
    answer = _post("/api/preshow/walk", {"fixture_id": fixture_id, "result": result})
    if isinstance(answer, dict):
        answer.pop("report", None)     # the page's re-scored check; preshow_check gives it
    return answer


@mcp.tool()
def resume_show(action: str = "check") -> dict:
    """After the lights server restarts mid-show: action "check" says what
    was interrupted (the cue stack is already back on its cue; effects and
    cue lists that were running wait for a resume). "resume" restarts those
    effects and brings the cue lists back paused where they were; "dismiss"
    forgets them. Only resume or dismiss when the user asked."""
    if action == "check":
        return _get("/api/show/resume")
    if action not in ("resume", "dismiss"):
        return {"success": False, "error": "action must be check, resume or dismiss"}
    return _post("/api/show/resume", {"dismiss": action == "dismiss"})


@mcp.tool()
def list_show_snapshots() -> dict:
    """Saved show snapshots, newest first: name, when, and what each holds."""
    return _get("/api/snapshots")


@mcp.tool()
def save_show_snapshot(name: str, note: str = "") -> dict:
    """Save the show (workspace with its scenes and chases, cue lists,
    cue stacks, groups, MIDI bindings, OSC settings, stage plan, rehearsal
    marks, waveforms) as one snapshot that can be restored later. Songs
    attached to timelines are NOT in it, only their names and checksums.
    name: up to 60 characters; note: up to 1000, line breaks kept. Longer
    is refused, not cut."""
    return _post("/api/snapshots", {"name": name, "note": note})


@mcp.tool()
def restore_show_snapshot(file: str, confirm: bool = False) -> dict:
    """Replace the whole show with a saved snapshot (file from
    list_show_snapshots) and restart QLC+. Only do this when the user asked
    for it; pass confirm=True. The current show is saved first as an
    automatic "Before restoring" snapshot, so it can be undone. Songs are
    not restored: `songs` in the answer lists each timeline whose song is
    now missing or different from the one saved (`songs_note` says it in
    words). Tell the user when it isn't empty."""
    return _post(f"/api/snapshots/{_q(file)}/restore", {"confirm": confirm})


# ---------------------------------------------------------------------------
# Chase management (issue #4) — time-based programming axis
# ---------------------------------------------------------------------------

@mcp.tool()
def list_chases() -> dict:
    """List every chase (Chaser function) in the loaded workspace.

    Returns each chase with id, name, step count, direction, run_order, and
    its function-level speed (fade_in_ms / hold_ms / fade_out_ms).
    """
    return _get("/api/chases")


@mcp.tool()
def describe_chase(chase: str) -> dict:
    """Return the full definition of a chase including each step's scene
    reference (with friendly name lookup) and per-step timing overrides.

    Useful before starting a chase or duplicating its structure into a
    new one. Accepts the chase's numeric ID or its name (case-insensitive).
    """
    return _get(f"/api/chases/{_q(chase)}")


@mcp.tool()
def create_chase(
    name: str,
    steps: list,
    fade_in_ms: int = 500,
    hold_ms: int = 2000,
    fade_out_ms: int = 500,
    direction: str = "Forward",
    run_order: str = "Loop",
    path: str = "AI Generated",
) -> dict:
    """Create a new chase referencing existing scenes.

    Each step can be:
      - a scene name string: "Warm Wash"
      - a scene numeric ID: 42
      - a dict with per-step overrides:
            {"scene": "Amber", "hold_ms": 4000, "fade_in_ms": 1000}

    Steps reference scenes by ID or case-insensitive name; the server
    resolves them and rejects the request if any step points at a
    non-existent scene.

    Args:
        name:        Display name for the chase (must be unique).
        steps:       Ordered list of steps. See above for accepted shapes.
        fade_in_ms:  Default fade-in time per step (ms). Per-step overrides
                     in the step dict take precedence.
        hold_ms:     Default hold time per step (ms).
        fade_out_ms: Default fade-out time per step (ms).
        direction:   "Forward" or "Backward".
        run_order:   "Loop", "SingleShot", "PingPong", or "Random".
        path:        Folder path within QLC+ for organization.

    To start the chase after creating it, call start_chase(name) or
    start_chase(id) with the returned chase ID.

    Example:
        create_chase(
            name="Sunset",
            steps=[
                {"scene": "Daylight", "hold_ms": 3000},
                {"scene": "Warm Wash", "hold_ms": 5000},
                {"scene": "Deep Amber", "hold_ms": 8000},
                {"scene": "Off",        "hold_ms": 2000},
            ],
            fade_in_ms=1500,
            fade_out_ms=1500,
            run_order="SingleShot",
        )
    """
    return _post("/api/chases", {
        "name": name,
        "steps": steps,
        "fade_in_ms":  int(fade_in_ms),
        "hold_ms":     int(hold_ms),
        "fade_out_ms": int(fade_out_ms),
        "direction":   direction,
        "run_order":   run_order,
        "path":        path,
    })


@mcp.tool()
def delete_chase(chase: str) -> dict:
    """Delete a chase from the workspace permanently.

    Accepts the chase's name or numeric ID. A chase that doesn't exist
    gives success=False with status_code 404 and the server's message.
    """
    return _delete(f"/api/chases/{_q(chase)}")


@mcp.tool()
def start_chase(chase: str) -> dict:
    """Start chase playback. Accepts name or numeric ID.

    QLC+ runs the chase according to its direction + run_order — it will
    loop forever for run_order: "Loop", play once for "SingleShot", etc.
    Use stop_chase() to stop a running loop.
    """
    return _post(f"/api/chases/{_q(chase)}/start", {})


@mcp.tool()
def stop_chase(chase: str) -> dict:
    """Stop chase playback. Accepts name or numeric ID.

    The fixtures stay in whatever state the last step left them in —
    follow with blackout() or activate_scene() to set a new state.
    """
    return _post(f"/api/chases/{_q(chase)}/stop", {})


@mcp.tool()
def strobe(
    rate: str | float | int,
    intensity: str | int | None = None,
    groups: list[str] | None = None,
) -> dict:
    """Strobe the targeted fixtures at the given rate.

    Uses each fixture's strobe channel where it has one — no need to know
    per-fixture channel offsets or DMX value ranges (the server maps rate →
    DMX value via the .qxf role parser). Fixtures with no strobe channel
    flash their dimmer (or colour channels) at the rate instead, capped at
    15 Hz, until rate "off" brings the look back.

    Args:
        rate:      Frequency in Hz (0-20). Use "off" / 0 / "0Hz" to stop.
                   Rates above 20Hz clamp to 20Hz (typically the fastest
                   stage fixtures will reliably strobe).
        intensity: Optional brightness applied to the fixture's dimmer
                   channel so the strobe is visible (0-255 / "75%" /
                   "+30" / "-20"). If omitted, brightness is left alone —
                   strobe happens at whatever level the fixture is
                   currently at.
        groups:    Optional list of group names to limit the strobe.
                   Omit to strobe every fixture.

    Common rates:
        1-3 Hz   — slow heartbeat / breathing
        5-8 Hz   — typical party strobe
        12-15 Hz — aggressive accent
        18-20 Hz — pulse-machine territory

    In the response, fixtures strobing by dimmer flash have status
    "flash"; only fixtures with no strobe, dimmer or colour channel are
    skipped. One dimmer flash runs at a time: a new strobe takes it over,
    and "off" (any groups), a full blackout or stopping a cue list ends it.
    """
    return _post("/api/action", {
        "action": "strobe",
        "parameters": {
            "rate": rate,
            "intensity": intensity,
        },
        "groups": groups,
    })


@mcp.tool()
def palette(assignments: dict) -> dict:
    """Assign different colors / Kelvin values to different groups in one
    round trip — the "set the room" primitive.

    Each entry in `assignments` maps a group name to a value. Value shapes:

      "warm"                                  → color preset name
      3200                                    → Kelvin number
      "5600K"                                 → Kelvin (with "K" suffix)
      {"color": "warm", "intensity": "70%"}   → explicit color
      {"kelvin": 3200, "intensity": "50%"}    → explicit Kelvin

    Numbers in the 1000–40000 range are interpreted as Kelvin; everything
    else as a color preset name (red, green, blue, warm, cool, amber,
    magenta, cyan, white, …).

    Use this for moves like three-point lighting:
        palette({
            "key-lights":  3200,         # tungsten
            "fill-lights": 5600,         # daylight
            "back-lights": "magenta",    # color accent
        })

    Returns per-group results so the agent can see what was applied to
    each group and detect partial failures.

    Args:
        assignments: dict mapping group name → value. Non-empty.
    """
    return _post("/api/action", {
        "action": "palette",
        "parameters": {"assignments": assignments},
    })


@mcp.tool()
def color_temperature(
    kelvin: float,
    intensity: str | int | None = None,
    groups: list[str] | None = None,
) -> dict:
    """Set the targeted fixtures to a Kelvin white balance.

    This is the right tool when an operator thinks in white-balance terms:
    "set the key lights to 5600K daylight", "drop the wash to 3200K tungsten",
    "candlelit mood at 1900K". The control server picks the right per-fixture
    strategy based on which color channels each fixture exposes — WWA fixtures
    use the warm + cool + amber mix, RGB fixtures use a CCT-to-RGB
    approximation, RGBW additionally drives the white channel.

    Args:
        kelvin:    Target color temperature in Kelvin. Clamped to 1800–10000.
                   Useful reference points:
                     - 1800: candle / firelight
                     - 2700: incandescent warm-white bulb
                     - 3200: tungsten / studio key
                     - 4000: cool-white fluorescent
                     - 5600: daylight
                     - 6500: pure white
                     - 7500: overcast / north-window
        intensity: Optional 0-255, percentage like "75%", or relative
                   "+30" / "-20". Defaults to full intensity.
        groups:    Optional list of group names to target. Omit for all
                   fixtures in the workspace.
    """
    return _post("/api/action", {
        "action": "color_temperature",
        "parameters": {
            "kelvin": float(kelvin),
            "intensity": intensity if intensity is not None else "255",
        },
        "groups": groups,
    })


@mcp.tool()
def fade(
    target: str = "0",
    duration: str = "3",
    groups: list[str] | None = None,
) -> dict:
    """Fade brightness to a target level over a duration in seconds.

    Args:
        target:   Absolute 0-255 (defaults to 0 = black).
        duration: Seconds for the fade (defaults to 3).
        groups:   Optional list of group names to target. Omit for all fixtures.
    """
    return _post("/api/action", {
        "action": "fade",
        "parameters": {"target": target, "duration": duration},
        "groups": groups,
    })


@mcp.tool()
def generate_scene(description: str, groups: list[str] | None = None, apply: bool = True) -> dict:
    """Generate a new scene from a natural-language description.

    Uses the control-server's AI provider to synthesize fixture values from the
    description. By default the scene is applied to the rig at once but NOT
    saved: call save_scene afterwards with the returned scene_xml to keep it.

    With apply=False nothing reaches the rig. Use it while someone is on stage
    or rehearsing. The result has scene_xml (for save_scene) and values,
    {"channel": level} for create_palette / create_palettes or a cue's
    recorded look {"values": ...}. With several groups there is one scene per
    group in "scenes", and "values" holds them all.

    Args:
        description: Free-form text, e.g. 'warm sunset', 'horror movie red glow'.
        groups:      Optional list of group names to target.
        apply:       False to generate without touching the rig.
    """
    return _post("/api/action", {
        "action": "generate_scene",
        "parameters": {"description": description, **({} if apply else {"apply": False})},
        "groups": groups,
    })


@mcp.tool()
def set_channel(fixture_id: int, channel: int, value: int) -> dict:
    """Set a single DMX channel on a fixture directly. Power-user escape hatch.

    Writes straight to the rig with no fade, preset or role mapping: a wrong
    channel can switch on a strobe, macro or motor mode. Prefer
    adjust_color, color_temperature, palette or activate_scene; use this
    only when the user asked for a specific channel value.

    Args:
        fixture_id: Fixture ID from list_fixtures().
        channel:    0-based channel offset within the fixture.
        value:      0-255.
    """
    return _post("/api/channel", {
        "fixture_id": int(fixture_id),
        "channel": int(channel),
        "value": max(0, min(255, int(value))),
    })


@mcp.tool()
def save_scene(
    name: str,
    scene_xml: str | None = None,
    snapshot: bool = False,
    path: str = "AI Generated",
) -> dict:
    """Save a scene to the workspace permanently.

    Provide either scene_xml (e.g. the value returned by generate_scene) OR
    set snapshot=True to capture the current live channel state.

    Args:
        name:      Display name for the saved scene.
        scene_xml: QLC+ Scene XML to inject: one <Function Type="Scene">
                   element. Mutually exclusive with snapshot.
        snapshot:  When True, capture current live state instead.
        path:      Folder path within QLC+ (defaults to 'AI Generated').
    """
    return _post("/api/scenes/save", {
        "name": name,
        "scene_xml": scene_xml or "",
        "snapshot": snapshot,
        "path": path,
    })


@mcp.tool()
def snapshot_scene(name: str, path: str = "AI Generated") -> dict:
    """Save the current live channel state as a new scene with the given name."""
    return _post("/api/scenes/snapshot", {"name": name, "path": path})


# ---------------------------------------------------------------------------
# Tier 1 — group CRUD
# ---------------------------------------------------------------------------

@mcp.tool()
def create_group(
    name: str,
    fixtures: list[int],
    description: str | None = None,
) -> dict:
    """Create a new fixture group (named subset of fixtures).

    Args:
        name:        Group name (must be unique). Used as the identifier.
        fixtures:    Fixture IDs to include. Use list_fixtures() to discover.
        description: Optional free-text description.
    """
    return _post("/api/groups", {
        "name": name,
        "fixtures": [int(f) for f in fixtures],
        "description": description or "",
    })


@mcp.tool()
def delete_group(name: str, force: bool = False) -> dict:
    """Delete a fixture group. A missing group gives success=False with
    status_code 404. Refused while timelines, effects, palettes or cue
    stacks name the group (the reply lists them in used_by) unless
    force=True; those then target nothing through that name."""
    return _delete(f"/api/groups/{_q(name)}" + ("?force=1" if force else ""))


@mcp.tool()
def update_group(
    name: str,
    new_name: str | None = None,
    description: str | None = None,
    fixtures: list[int] | None = None,
) -> dict:
    """Rename a group, update its description, or replace its fixture list.

    Pass only the fields you want to change. The fixture list, if provided,
    REPLACES the existing one (use add_fixtures_to_group / remove_fixtures_from_group
    for incremental edits).
    """
    payload: dict[str, Any] = {}
    if new_name is not None:
        payload["name"] = new_name
    if description is not None:
        payload["description"] = description
    if fixtures is not None:
        payload["fixtures"] = [int(f) for f in fixtures]
    return _patch(f"/api/groups/{_q(name)}", payload)


@mcp.tool()
def add_fixtures_to_group(name: str, fixtures: list[int]) -> dict:
    """Append fixture IDs to an existing group (preserves current members)."""
    return _post(f"/api/groups/{_q(name)}/fixtures", {
        "fixtures": [int(f) for f in fixtures],
    })


@mcp.tool()
def remove_fixtures_from_group(name: str, fixtures: list[int]) -> dict:
    """Remove fixture IDs from a group. Missing IDs are ignored silently."""
    return _delete(f"/api/groups/{_q(name)}/fixtures", {"fixtures": [int(f) for f in fixtures]})


# ---------------------------------------------------------------------------
# Tier 1 — scene management
# ---------------------------------------------------------------------------

@mcp.tool()
def describe_scene(scene: str) -> dict:
    """Return the contents of a saved scene: per-fixture channel values.

    Useful before activating a scene, or to reason about what to change.
    Returns the fixture name, each channel's offset/name/role, and its value.
    Accepts scene name or numeric ID.
    """
    return _get(f"/api/scenes/{_q(scene)}")


@mcp.tool()
def delete_scene(scene: str) -> dict:
    """Delete a saved scene from the workspace permanently. Accepts name or ID."""
    return _delete(f"/api/scenes/{_q(scene)}")


@mcp.tool()
def rename_scene(
    scene: str,
    new_name: str,
    path: str | None = None,
) -> dict:
    """Rename a saved scene. Accepts the current name or numeric ID.

    Args:
        scene:    Current name or ID of the scene.
        new_name: New name.
        path:     Optional new folder path within QLC+ (e.g. "AI Generated").
    """
    payload: dict[str, Any] = {"name": new_name}
    if path is not None:
        payload["path"] = path
    return _patch(f"/api/scenes/{_q(scene)}", payload)


@mcp.tool()
def update_scene(scene: str, from_rig: bool = False, fade: str | None = None, all_fixtures: bool = False) -> dict:
    """Change a saved scene without renaming it.

    fade sets the scene's own fade-in ("2s", or ms; "0" snaps), used
    whenever it's recalled without a fade of its own.

    from_rig=True re-records the scene: its saved levels are overwritten
    with what the rig shows now (its own fixtures, or every fixture with
    all_fixtures=True). That can't be undone, so only pass it when the user
    asked to update the scene from the current look."""
    if not from_rig and fade in (None, ""):
        return {"success": False, "error": "Nothing to change: pass from_rig=True and/or fade"}
    result: dict = {"success": True}
    if from_rig:
        result = _post(f"/api/scenes/{_q(scene)}/record", {"all": all_fixtures})
        if not result.get("success"):
            return result
    if fade not in (None, ""):
        result = _patch(f"/api/scenes/{_q(scene)}", {"fade": fade})
    return result


@mcp.tool()
def duplicate_scene(scene: str, new_name: str) -> dict:
    """Copy an existing scene under a new name.

    Useful for "start from the warm scene but bluer" — duplicate, then
    use describe_scene + set_channel or save_scene to tweak the copy.
    """
    return _post(f"/api/scenes/{_q(scene)}/duplicate", {"name": new_name})


# ---------------------------------------------------------------------------
# Tier 1 — visual ping, safety, batch
# ---------------------------------------------------------------------------

@mcp.tool()
def identify_fixture(
    fixture_id: int,
    duration: float = 2.0,
    pulses: int = 4,
) -> dict:
    """Flash a single fixture so the operator can see which physical light it is.

    Pulses the brightness channels on-off-on-off for `duration` seconds
    (default 2s, max 10s), then restores the previous channel values.

    Useful during rig setup: "I'm flashing fixture 3, is that the front-left par?"

    Args:
        fixture_id: Fixture ID from list_fixtures().
        duration:   Total pattern length in seconds (0.5–10).
        pulses:     Number of on-off cycles within that duration (1–10).
    """
    return _post(f"/api/fixtures/{int(fixture_id)}/identify", {
        "duration": float(duration),
        "pulses": int(pulses),
    })


@mcp.tool()
def blackout(groups: list[str] | None = None) -> dict:
    """Instantly zero every channel on the targeted fixtures.

    Distinct from fade(target: "0"): blackout writes EVERY channel on the
    fixture, not just brightness-role channels, so any active strobe,
    macro, or color state is also cleared. Use for "kill it all" moments.

    Args:
        groups: Optional list of group names to target. Omit for the entire rig.
    """
    return _post("/api/blackout", {"groups": groups})


# ---------------------------------------------------------------------------
# Audio reactivity (issue #12) — needs a USB mic on the Pi
# ---------------------------------------------------------------------------

@mcp.tool()
def get_audio_state() -> dict:
    """Mic and effect state: available, enabled, bpm, level (0-1),
    last_onset_kind, sensitivity, and the running effect under "react"."""
    return _get("/api/audio")


@mcp.tool()
def enable_audio_react(
    effect: str = "flash",
    react_to: str = "any",
    decay_ms: int = 250,
    groups: list[str] | None = None,
    sensitivity: float | None = None,
    bands: dict[str, list[str | int]] | None = None,
    decay_style: str = "smooth",
    vibrate_hz: float | None = None,
    strobe: bool = False,
    timing: str = "hit",
    when_quiet: str | None = None,
    quiet_after_s: float = 4.0,
    step_on: str = "beat",
    colors: str | list[str] = "rainbow",
    spread: bool = False,
    step_fade_ms: int = 0,
    warmth: float = 0.0,
) -> dict:
    """Start listening to the mic and make the lights react.

    Args:
        effect: "flash" — brightness jumps to full on each hit and fades back
            to the current look over decay_ms. "amplitude" — colour follows
            loudness, deep blue when quiet through violet and red to amber
            when loud. "spectrum" — bands to fixtures: each fixture follows
            the loudness of the low, mid or high band (red, amber, blue on
            RGB fixtures). "steps" — colour steps: colour lights change to
            the next colour in a set on each beat, bar or hit. "tone" —
            colour from the sound: colour lights drift from deep red for
            bass-heavy music through amber to blue for bright music.
        react_to: Which hits flash: "any", "kick" (low thump) or "snare"
            (bright crack, also claps and hats). Ignored by "amplitude".
        decay_ms: Flash fade-back time, 50-2000 ms. Short (~150) for fast
            music, long (~600) for slow.
        groups: Optional group names to limit the effect. Omit for every fixture.
        sensitivity: Optional noise gate (RMS, e.g. 0.02). Lower reacts to
            quieter sound. Usually better set with the Calibrate button.
        bands: Spectrum only. Which fixtures follow which band, e.g.
            {"low": ["back"], "mid": ["front"], "high": [3, 4]} (group names
            or fixture IDs). Omit to split the fixtures into thirds, left to
            right across the Stage plan.
        decay_style: Flash only. "smooth" (default) fades back evenly.
            "vibrate" flickers fast as it fades, so hits shimmer out; the
            jitter shrinks with the fade and lands on the look underneath.
            A harder hit vibrates longer and deeper. Use a longer decay_ms
            (~600) so the shimmer shows.
        vibrate_hz: Vibrate only. Jitter rate, 4-15 Hz (default 12). Capped at
            15 because effects render ~33 times a second.
        strobe: Vibrate only. Fixtures with a strobe channel (e.g. SlimPAR
            Pro W) strobe through the first part of the fade; the rest
            flicker with their dimmer.
        timing: Flash only. "hit" (default) flashes on each hit the mic
            hears, so a little after the sound. "beat" flashes on the beat
            the mic is following, ahead of the sound by the beat offset, so
            it lands with the beat; it flashes on hits until there is a
            beat, and react_to is not used while it has one.
        when_quiet: What the lights do when the music stops. Omit to keep
            reacting. "base" fades to the look underneath the effect, "dark"
            fades out, or give a scene name to fade to that scene. The effect
            comes back as soon as there is sound again.
        quiet_after_s: Seconds of quiet before when_quiet applies, 1-60
            (default 4).
        step_on: Steps only. When the colour changes: "beat" (default, on
            the beat the mic is following), "bar" (each bar's first beat),
            "phrase" (every 4 bars), "kick", "snare" or "hit" (any hit).
            Beat, bar and phrase step on hits until the mic has the beat.
        colors: Steps only. A set: "rainbow", "warm", "cool", "club" or
            "fire"; or a list of 2-16 "#rrggbb" colours.
        spread: Steps only. True gives each light the next colour along, so
            the colours move across the rig; false (default) changes them
            all together.
        step_fade_ms: Steps only. 0 (default) cuts to the next colour; up to
            2000 fades.
        warmth: Tone only. -0.5 (cooler) to 0.5 (warmer), default 0: shifts
            the whole colour range for music that sits at one end.

    Calling it again changes the effect without restarting the mic.
    Fails with "unavailable" when the Pi has no audio libraries or mic.
    """
    payload: dict[str, Any] = {"effect": effect, "react_to": react_to, "decay_ms": int(decay_ms)}
    if effect == "tone" and warmth:
        payload["warmth"] = float(warmth)
    if effect == "steps":
        payload.update({"step_on": step_on, "colors": colors, "spread": bool(spread),
                        "step_fade_ms": int(step_fade_ms)})
    if when_quiet:
        payload["quiet"] = {"look": when_quiet, "after_s": float(quiet_after_s)}
    if groups:
        payload["groups"] = groups
    if sensitivity is not None:
        payload["sensitivity"] = float(sensitivity)
    if bands:
        payload["bands"] = bands
    if decay_style and decay_style != "smooth":
        payload["decay_style"] = decay_style
        if vibrate_hz is not None:
            payload["vibrate_hz"] = float(vibrate_hz)
        payload["strobe"] = bool(strobe)
    if timing and timing != "hit":
        payload["timing"] = timing
    return _post("/api/audio/enable", payload)


@mcp.tool()
def disable_audio_react() -> dict:
    """Stop the mic and the effect, and put back the look from before it."""
    return _post("/api/audio/disable")


@mcp.tool()
def set_audio_sensitivity(level: float) -> dict:
    """Set the mic's noise gate (RMS 0-1, typically 0.005-0.1) without
    restarting. Lower reacts to quieter sounds; raise it if talking or
    footsteps trigger flashes."""
    return _post("/api/audio/sensitivity", {"sensitivity": float(level)})


# ---------------------------------------------------------------------------
# Diagnostics (issue #9)
# ---------------------------------------------------------------------------

@mcp.tool()
def test_dmx(
    duration: float = 5.0,
    groups: list[str] | None = None,
) -> dict:
    """Run a known-good color sweep (red → green → blue → restore) across
    every targeted fixture's color channels.

    Used to verify DMX is actually reaching the rig — "if you don't see
    the sweep, the problem is somewhere between this server and the
    fixtures." Channel values are snapshotted before the test and
    restored at the end, so the rig returns to its pre-test look.

    Args:
        duration: Total seconds for the sweep (2.0–30.0, default 5.0).
        groups:   Optional list of group names to limit the test to.
                  Omit to sweep every fixture in the workspace.
    """
    return _post("/api/diagnostics/test_dmx", {
        "duration": float(duration),
        "groups": groups,
    })


@mcp.tool()
def get_logs(service: str, n: int = 50) -> dict:
    """Read the last N lines of a service's systemd journal.

    Useful when diagnosing a misbehaving rig — pull recent log lines
    instead of asking the user to SSH in.

    Args:
        service: One of "qlcplus-web", "lighting-control",
                 "lighting-mcp", "nginx", "dmx-monitor". Other names are
                 rejected.
        n:       Number of lines to return (1–500, default 50).
    """
    return _get(f"/api/diagnostics/logs/{_q(service)}", params={"n": int(n)})


@mcp.tool()
def get_system_info() -> dict:
    """Return Pi-level health: CPU temperature, load average, memory,
    disk usage, uptime, USB devices (ENTTEC filter), and systemd unit
    status for the lighting services.

    All fields are best-effort — anything not available on this platform
    (e.g. CPU temp on a non-Linux dev machine) is reported as null
    rather than failing the whole call.
    """
    return _get("/api/diagnostics/system")


@mcp.tool()
def rf_scan() -> dict:
    """Survey the 2.4 GHz Wi-Fi band from the Pi's radio and analyse it for
    wireless-DMX interference: spectral-mask overlap per channel, a
    recommended D-Fi channel (1-16, estimated frequencies), suggestions,
    and what the scan can't see. Only works on the Pi itself. Takes a few
    seconds; doesn't change the lights."""
    return _post("/api/diagnostics/rf_scan", {})


@mcp.tool()
def batch_action(
    actions: list[dict],
    stop_on_error: bool = True,
) -> dict:
    """Execute an ordered list of actions in one HTTP round trip.

    Each item in `actions` is a dict with the same shape as a single
    /api/action call:
        { "action": "adjust_color", "parameters": {...}, "groups": [...] }

    Use this for compound moves like setting key/fill/back to different
    colors at once (3 actions → 1 round trip).

    Every step writes straight to the rig as it runs; there is no preview
    or undo, and steps already applied stay applied if a later one fails.

    Args:
        actions:       Ordered list of action specs.
        stop_on_error: If True (default), aborts at the first failure and
                       skips remaining steps. If False, continues through
                       errors and reports per-step results.
    """
    return _post("/api/batch", {
        "actions": actions,
        "stop_on_error": bool(stop_on_error),
    })


# ---------------------------------------------------------------------------
# Resources — discovery context bundled into one read
# ---------------------------------------------------------------------------

@mcp.resource("lights://workspace")
def workspace_resource() -> dict:
    """One-shot snapshot of fixtures, groups, scenes, templates, and status.

    Useful as a single context payload at the start of a session so the LLM
    knows what's available without making many tool calls.
    """
    return {
        "status": _safe_get("/api/status"),
        "fixtures": _safe_get("/api/fixtures").get("fixtures", []),
        "groups": _safe_get("/api/groups").get("groups", []),
        "scenes": _safe_get("/api/scenes").get("scenes", []),
        "templates": _safe_get("/api/templates").get("templates", []),
    }


def _safe_get(path: str) -> dict:
    try:
        return _get(path)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def _bearer_ok(header: str | None, token: str) -> bool:
    """Constant-time check of an `Authorization: Bearer <token>` header."""
    if not header or not header.startswith("Bearer "):
        return False
    supplied = header[len("Bearer "):]
    return hmac.compare_digest(supplied, token)


# DNS rebinding: a web page can point its own domain at the Pi's LAN address
# and then reach /mcp as same-origin. Like the control server, answer only to
# local-network host names plus the ones the install names. Kept in step with
# _host_allowed in control-server/app.py (this process can't import it).
_LOCAL_HOST_SUFFIXES = (
    ".local", ".localhost", ".lan", ".home", ".home.arpa", ".internal",
    ".localdomain", ".intranet", ".corp", ".ts.net",
)


def _split_host(host: str | None) -> tuple[str, str]:
    """'name:port' / '[v6]:port' / 'name' -> (lowercase name, port or '')."""
    host = (host or "").strip().lower()
    if host.startswith("["):
        name, _, rest = host[1:].partition("]")
        return name, rest[1:] if rest.startswith(":") else ""
    if host.count(":") > 1:  # bare IPv6 without brackets
        return host, ""
    name, _, port = host.partition(":")
    return name, port


def _parse_allowed_hosts(*values: str | None) -> frozenset:
    """Comma- or space-separated host names from env values, without ports."""
    out = set()
    for value in values:
        for item in re.split(r"[,\s]+", value or ""):
            if item.strip():
                out.add(item.strip() if item.strip() == "*" else _split_host(item)[0].rstrip("."))
    return frozenset(out)


def _host_allowed(host_header: str | None, extra: frozenset = frozenset()) -> bool:
    """Whether a Host header names this server on the local network. "*" in
    *extra* allows everything."""
    if "*" in extra:
        return True
    name = _split_host(host_header)[0].rstrip(".")
    if not name:
        return False
    if name in extra or name == "localhost" or "." not in name:
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    return name.endswith(_LOCAL_HOST_SUFFIXES)


EXTRA_ALLOWED_HOSTS = _parse_allowed_hosts(
    os.getenv("LIGHTS_ALLOWED_HOSTS"), os.getenv("PI_HOST"), os.getenv("TAILSCALE_HOST"),
    os.getenv("PI_HOSTNAME"),
)


class _HostCheckMiddleware:
    """ASGI middleware answering 421 to a Host this server doesn't go by."""

    def __init__(self, app, extra: frozenset = frozenset()):
        self.app = app
        self.extra = extra

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers") or [])
        host = headers.get(b"host", b"").decode("latin-1")
        if not _host_allowed(host, self.extra):
            print(f"[mcp] refused request for host {host!r}", file=sys.stderr)
            response = JSONResponse(
                {"error": "unknown host name; add it to LIGHTS_ALLOWED_HOSTS in "
                          "~/mcp-server/.env to allow it"},
                status_code=421)
            return await response(scope, receive, send)
        return await self.app(scope, receive, send)


class _BearerAuthMiddleware:
    """ASGI middleware rejecting requests without a valid bearer token."""

    def __init__(self, app, token: str):
        self.app = app
        self.token = token

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        headers = dict(scope.get("headers") or [])
        auth_header = headers.get(b"authorization", b"").decode("latin-1") or None
        if not _bearer_ok(auth_header, self.token):
            response = JSONResponse({"error": "unauthorized"}, status_code=401)
            return await response(scope, receive, send)

        return await self.app(scope, receive, send)


# ---------------------------------------------------------------------------
# Extensions (docs/EXTENSIONS.md)
# ---------------------------------------------------------------------------
# Installed packages add tools through a `lightspi.mcp` entry point that
# resolves to register(mcp, control). `control` carries the helpers above, so
# their tools reach the control server (and the extension's own routes under
# /api/ext/<name>) over HTTP with the same auth. This process has its own
# venv, so it can't import control-server/extensions.py; the switches below
# match it (LIGHTS_EXTENSIONS=off, LIGHTS_EXTENSIONS_DISABLED=a,b).

MCP_EXTENSION_GROUP = "lightspi.mcp"
_EXTENSIONS_OFF = frozenset({"0", "off", "false", "no", "none"})


def load_mcp_extensions(entry_points=None, env=None, server: FastMCP | None = None) -> list[dict[str, Any]]:
    """Let each installed extension register its tools. One that fails is
    reported on stderr and skipped; it never stops the server. Tools it
    registered before failing stay registered."""
    import importlib.metadata
    from types import SimpleNamespace

    env = os.environ if env is None else env
    server = mcp if server is None else server
    if (env.get("LIGHTS_EXTENSIONS") or "").strip().lower() in _EXTENSIONS_OFF:
        return []
    disabled = {n.strip().lower() for n in (env.get("LIGHTS_EXTENSIONS_DISABLED") or "").split(",") if n.strip()}
    if entry_points is None:
        try:
            entry_points = importlib.metadata.entry_points(group=MCP_EXTENSION_GROUP)
        except Exception:
            entry_points = []
    control = SimpleNamespace(get=_get, post=_post, patch=_patch, delete=_delete, q=_q)
    results: list[dict[str, Any]] = []
    for ep in sorted(entry_points, key=lambda e: str(e.name)):
        name = str(ep.name).strip().lower()
        if name in disabled:
            results.append({"name": name, "status": "disabled"})
            continue
        try:
            register = ep.load()
            register(server, control)
        except KeyboardInterrupt:
            raise
        except BaseException as e:
            error = f"{type(e).__name__}: {e}"
            print(f"[mcp] extension {name} failed, skipped: {error}", file=sys.stderr)
            results.append({"name": name, "status": "failed", "error": error})
            continue
        print(f"[mcp] extension {name} loaded", file=sys.stderr)
        results.append({"name": name, "status": "loaded"})
    return results


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

def main() -> None:
    print(f"[mcp] backend: {CONTROL_URL}", file=sys.stderr)
    load_mcp_extensions()
    print(f"[mcp] listening: http://{MCP_HOST or '*'}:{MCP_PORT}{MCP_PATH}", file=sys.stderr)

    import uvicorn

    uvicorn.run(build_http_app(), host=MCP_HOST, port=MCP_PORT)


def build_http_app(token: str | None = None, extra_hosts: frozenset | None = None):
    """The streamable-HTTP app with the Host check outermost, then the bearer
    gate when a token is set."""
    token = MCP_BEARER_TOKEN if token is None else token
    http_app = mcp.streamable_http_app()
    if token:
        print("[mcp] bearer token auth enabled on /mcp", file=sys.stderr)
        http_app.add_middleware(_BearerAuthMiddleware, token=token)
    # Added last, so it runs first: an unknown host gets 421 before any 401.
    http_app.add_middleware(
        _HostCheckMiddleware,
        extra=EXTRA_ALLOWED_HOSTS if extra_hosts is None else extra_hosts)
    return http_app


if __name__ == "__main__":
    main()
