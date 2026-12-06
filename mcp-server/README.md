# Lights MCP Server

Model Context Protocol (MCP) server that exposes the QLC+ lighting control
system to LLM agents (Claude Desktop, ChatGPT, Cursor, custom clients).

Runs as a thin wrapper over the control-server Flask REST API — the Flask app
owns the persistent QLC+ WebSocket, so this process stays stateless and crash-
safe to restart.

## Transport

- **Streamable HTTP** at `http://lights.local:5001/mcp` (default)
- LAN-only by default; bind via `MCP_HOST` / `MCP_PORT` env vars
- Bearer token gate enforced when `LIGHTS_PASSWORD` (or the legacy
  `MCP_BEARER_TOKEN`) is set — see [Auth](../docs/MCP_SERVER.md#auth)

## Architecture

```
LLM Client  ──HTTP/MCP──▶  lighting-mcp.service  ──HTTP/REST──▶  lighting-control.service  ──WS──▶  QLC+
   (Claude Desktop,         (this server, :5001)                  (Flask app, :5000)               (:9999)
    ChatGPT, etc.)
```

## Tools

**Discovery (read-only):**
- `get_status` — overall health (AI provider, QLC+, workspace, WebSocket)
- `list_fixtures` — every fixture with channel metadata
- `get_fixture_channels(fixture_id)` — per-channel role/colour info for one fixture
- `list_groups` — fixture groups
- `list_scenes` — saved scenes in workspace
- `list_templates` — built-in templates
- `get_channel_values` — live DMX channel snapshot

**Actions (write):**
- `activate_scene(scene)` — apply existing saved scene by name or id
- `apply_template(template, groups?)` — apply built-in template
- `adjust_brightness(value, groups?)` — set/nudge brightness (0-255, '%', '+/-')
- `adjust_color(color, intensity?, groups?)` — set color preset
- `color_temperature(kelvin, intensity?, groups?)` — Kelvin white balance (1800–10000K), role-aware per fixture type
- `palette(assignments)` — set different colors / Kelvin values on different groups in one round trip (key/fill/back in a single call)
- `strobe(rate, intensity?, groups?)` — strobe targeted fixtures at a given Hz rate (0–20Hz, or "off"). Uses each fixture's strobe channel; fixtures without one flash their dimmer at the rate instead.
- `fade(target, duration, groups?)` — fade to target over seconds
- `generate_scene(description, groups?)` — AI-synthesized scene, applied live
- `set_channel(fixture_id, channel, value)` — direct DMX channel write
- `save_scene(name, scene_xml?, snapshot?, path?)` — persist a scene
- `snapshot_scene(name, path?)` — save current live state as a new scene
- `blackout(groups?)` — instant kill-all (zeroes every channel on targeted fixtures)
- `batch_action(actions[], stop_on_error?)` — ordered list of actions in one round trip
- `identify_fixture(fixture_id, duration?, pulses?)` — pulse a fixture so the operator can locate it physically

**Group management:**
- `create_group(name, fixtures[], description?)` — new named subset
- `delete_group(name)` — remove a group
- `update_group(name, new_name?, description?, fixtures?)` — rename, retag, or replace members
- `add_fixtures_to_group(name, fixtures[])` — append members
- `remove_fixtures_from_group(name, fixtures[])` — drop members

**Scene management:**
- `describe_scene(scene)` — per-fixture channel breakdown of a saved scene
- `delete_scene(scene)` — remove a scene from the workspace
- `rename_scene(scene, new_name, path?)` — rename and/or re-folder
- `duplicate_scene(scene, new_name)` — copy under a new name for tweaking

**Chase management:**
- `list_chases()` — every chase in the workspace
- `describe_chase(chase)` — full step list with resolved scene names + per-step timing
- `create_chase(name, steps[], fade_in_ms?, hold_ms?, fade_out_ms?, direction?, run_order?, path?)` — build from name + ordered scene references; each step can override timing
- `delete_chase(chase)` — remove from workspace
- `start_chase(chase)` — begin playback (loops unless run_order is SingleShot)
- `stop_chase(chase)` — halt playback, fixtures hold their current state

**Cue lists (audio-synced shows):**
- `list_cue_lists()` — every saved cue list with runtime status
- `describe_cue_list(cue_list)` — full cue array + runtime status
- `get_active_cue_lists()` — only currently-playing lists, with elapsed time
- `create_cue_list(name, cues[], description?)` — build from name + cue array. Each cue has a timestamp (`at: "0:32"` or `at_ms: 32000`) and an action (scene, chase, or any execute_lighting_action).
- `update_cue_list(cue_list, new_name?, description?, cues?)` — rename / re-describe / replace cues
- `delete_cue_list(cue_list)` — remove (stops playback if running)
- `go_cue_list(cue_list)` — GO from the top; sync with your audio source by pressing GO at track start
- `stop_cue_list(cue_list)` — halt; fixtures hold last fired state

**Diagnostics:**
- `test_dmx(duration?, groups?)` — R → G → B → restore sweep to verify DMX reaches the rig
- `get_logs(service, n?)` — last N lines of a service's systemd journal (allowlisted: qlcplus-web, lighting-control, lighting-mcp, nginx)
- `get_system_info()` — Pi-level health: CPU temp, load, memory, disk, uptime, USB, service status

**Workspaces:**
- `list_workspaces()` — workspace files on the Pi, active one flagged
- `get_current_workspace()` — name and path of the active workspace
- `load_workspace(name)` — switch the active workspace
- `create_workspace(name, ...)` — new workspace, empty or copied from another
- `delete_workspace(name)` — delete a workspace (refuses the active one)

**Resources:**
- `lights://workspace` — one-shot dump of fixtures + groups + scenes + templates + status

## Local development

```bash
cd mcp-server
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Point at a running control-server (default: http://localhost:5000)
export CONTROL_URL=http://localhost:5000

python3 server.py
# → listening on http://0.0.0.0:5001/mcp
```

Then connect a client:
```bash
# Inspect the server with the MCP CLI
mcp dev server.py

# Or wire it into Claude Desktop / Cursor config:
#   "qlc-lights": { "url": "http://lights.local:5001/mcp" }
```

## Installation on the Pi

```bash
./lightsctl.sh mcp-install     # creates systemd unit, installs deps, starts service
./lightsctl.sh mcp-status      # systemctl status
./lightsctl.sh mcp-logs        # journalctl -u lighting-mcp.service
./lightsctl.sh mcp-restart     # restart after config changes
./lightsctl.sh mcp-uninstall   # remove service + firewall rule
```

## Configuration (env vars)

| Variable           | Default                 | Notes                                       |
|--------------------|-------------------------|---------------------------------------------|
| `CONTROL_URL`      | `http://localhost:5000` | URL of the control-server Flask app         |
| `MCP_HOST`         | *(empty)*               | Bind address; empty = all interfaces, IPv4+IPv6 |
| `MCP_PORT`         | `5001`                  | Listen port                                 |
| `MCP_PATH`         | `/mcp`                  | URL path mounted by Streamable HTTP         |
| `LIGHTS_PASSWORD`  | _(unset)_               | Bearer token required on `/mcp` when set, and sent to the control server on every call — must be the same value as the control server's login |
| `MCP_BEARER_TOKEN` | _(unset)_               | Legacy fallback bearer token, used only if `LIGHTS_PASSWORD` is unset |
| `MCP_HTTP_TIMEOUT` | `30`                    | Seconds for upstream Flask calls            |
