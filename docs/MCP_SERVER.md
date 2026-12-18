# MCP Server Architecture

The MCP server at `mcp-server/server.py` runs as `lighting-mcp.service` on the
Pi and exposes the lighting rig as a [Model Context Protocol](https://modelcontextprotocol.io)
endpoint at `http://lights.local:5001/mcp`. Any MCP-capable client — Claude
Desktop, ChatGPT, Cursor, custom agent — can connect, discover fixtures /
groups / scenes, and issue commands without hand-rolling REST integrations.

```
LLM agent ──MCP/HTTP──▶ lighting-mcp.service ──HTTP──▶ lighting-control.service ──WS──▶ QLC+
            (Claude Desktop,  :5001/mcp                 :5000 (Flask)                    :9999
             ChatGPT, custom)
```

## Design

**Thin wrapper, not a reimplementation.** The MCP server holds no QLC+
connection of its own. It makes HTTP calls into the Flask control server on
`localhost:5000`, preserving the "single writer" invariant on the persistent
QLC+ WebSocket (see [CONTROL_SERVER_ARCHITECTURE.md](CONTROL_SERVER_ARCHITECTURE.md#why-a-single-persistent-websocket)).
Restarting the MCP server is safe — it has no state to lose.

**Sibling systemd service.** `lighting-mcp.service` is ordered
`After=lighting-control.service` with `Wants=`, so the Flask backend is up
before the MCP wrapper starts. They live and die independently otherwise.

**Streamable HTTP transport.** Chosen over stdio because the agents are
remote (laptops, phones, cloud services) and the Pi is on the studio LAN.
Streamable HTTP also makes it trivial to put behind the existing
nginx/stunnel TLS reverse proxy for off-LAN access.

**No AI in this process.** When an LLM agent calls `adjust_color("warm")`,
the MCP server posts directly to `/api/action` on Flask, bypassing the
control server's natural-language interpreter. The LLM is already on the
other end of the MCP socket — interpreting its structured tool call as
English and re-running it through another LLM would be wasted latency.

## Process & Ports

| Service                  | Port   | Owner of QLC+ WebSocket? |
|--------------------------|--------|--------------------------|
| `qlcplus-web.service`    | 9999   | listens (server)         |
| `lighting-control.service` | 5000 | yes — single persistent  |
| `lighting-mcp.service`   | 5001   | no — calls Flask over HTTP |

## Tool Catalog

All 102 tools are defined in [mcp-server/server.py](../mcp-server/server.py).

### The in-app Chat agent uses this catalog (#201)

The Chat tab's agent runs these same tools. `control-server/mcp_tools.py`
is generated from `server.py` (each `@mcp.tool()` function's code, with
its `_get`/`_post`/`_patch`/`_delete` pointed at Flask in-process), and
the LLM sees the same parameters and docstrings an MCP client does. Which
tools Chat gets is a setting: Settings → **Chat tools**, or
`GET`/`PUT /api/chat/tools`.

| Preset | What Chat can use |
|---|---|
| **Operator** (default) | Read anything; run scenes, cue lists, cue stacks, chases, effects, palettes, audio; pre-show check and snapshot saving. No deletes, no create/update of show structure, no workspace switching, no raw DMX. |
| **Show builder** | All 102 tools. |
| **Custom** | Per-section and per-tool choices. A tool with no saved choice follows its operator-safe flag. |

`PUT /api/chat/tools` takes `{"preset": "operator" | "builder" | "custom",
"tools": {"create_effect": true, ...}}` (`tools` only for custom) and
returns the grouped view the panel draws. The setting lives in
`~/.qlcplus/chat_tools.json` and is part of show snapshots.

With `LIGHTS_PASSWORD` set, `set_channel`, `batch_action`,
`load_workspace`, `delete_workspace`, `restore_show_snapshot` and
`get_logs` are off for Chat whatever the setting says (MCP clients still
have them: they hold the password themselves).

**Adding or changing an MCP tool:**

1. Edit `mcp-server/server.py`. Tool bodies may only use `_get`, `_post`,
   `_patch`, `_delete` and `_q`, so the code also runs in-process.
2. Give the tool a section and an operator-safe flag in
   `control-server/chat_tools.py` (`TOOLS`).
3. Regenerate: `python control-server/chat_tools.py`.

`tests/test_chat_tools.py` fails when a tool is missing from `TOOLS` or
`mcp_tools.py` is stale, and an integration test checks that Chat's
parameters match the MCP schemas. Older Chat names
(`update_scene_from_rig`, `save_palette`) still run for conversations that
used them.

Chat's calls also have [flash limits](CONTROL_SERVER_ARCHITECTURE.md#flash-limits-on-chats-tools):
over 3 flashes a second, a person has to allow the action in the Chat tab. MCP
clients have no such limit, because their requests count as local. A new
tool's route must be listed in `control-server/flash_guard.py`.

Write tools return the control server's error body on failure
(`{"success": false, "status_code": 404, "error": "Scene not found: X"}`)
rather than raising, and read tools do the same. Names passed into URL
paths (scenes, groups, cue lists, palettes) are URL-quoted, so `?`, `#`
and spaces in a name are safe.

### Discovery (read-only)

| Tool                     | Returns                                       |
|--------------------------|-----------------------------------------------|
| `get_status`             | AI provider, QLC+ service, workspace, WS state |
| `list_fixtures`          | All fixtures with `channel_info` from `.qxf`   |
| `get_fixture_channels`   | Per-channel role/preset/colour for one fixture |
| `list_groups`            | Fixture groups (named subsets)                 |
| `list_scenes`            | Saved scene functions in workspace             |
| `list_templates`         | Built-in templates (party, ambient, …)         |
| `get_channel_values`     | Live DMX channel snapshot                      |

### Actions (write)

| Tool                | Effect                                                        |
|---------------------|---------------------------------------------------------------|
| `activate_scene`    | Apply existing saved scene by name or numeric ID              |
| `apply_template`    | Apply a built-in template, optionally to a list of groups     |
| `adjust_brightness` | Set/nudge master/dimmer (`0-255`, `'75%'`, `'+30'`, `'-20'`)  |
| `adjust_color`      | Set a color preset (red, warm, cool, …) with optional intensity |
| `color_temperature` | Set Kelvin white balance (1800K–10000K), role-aware per fixture type |
| `palette`           | Assign different colors / Kelvin values to different groups in one call |
| `strobe`            | Strobe targeted fixtures at a given Hz rate (0-20Hz, or "off") |
| `flash`             | Flash groups, fixtures or a palette on top of the look for `seconds` (default 1; 0 holds it) |
| `release_flash`     | Let go of a held flash by hold id or key, or every flash      |
| `list_flashes`      | The flashes held now, however they were pressed               |
| `fade`              | Fade brightness to target over N seconds                      |
| `generate_scene`    | AI-synthesize a scene from a description and apply live, or with `apply=False` return its XML and levels without touching the rig |
| `set_channel`       | Direct DMX channel write (power-user escape hatch)            |
| `save_scene`        | Persist a scene XML (e.g. from `generate_scene`) to workspace |
| `snapshot_scene`    | Capture current live state as a new saved scene               |
| `blackout`          | Instantly zero every channel on targeted fixtures (kill-all)  |
| `batch_action`      | Execute an ordered list of actions in a single round trip     |
| `identify_fixture`  | Flash a single fixture on/off so the operator can locate it physically |

### Group management

| Tool                       | Effect                                              |
|----------------------------|-----------------------------------------------------|
| `create_group`             | New fixture group from a name + fixture IDs         |
| `delete_group`             | Remove a group; refused while something uses it unless `force` |
| `update_group`             | Rename, change description, or replace fixture list |
| `add_fixtures_to_group`    | Append fixtures to an existing group                |
| `remove_fixtures_from_group` | Remove fixtures from an existing group            |

### Scene management

| Tool               | Effect                                                        |
|--------------------|---------------------------------------------------------------|
| `describe_scene`   | Return per-fixture channel values for a saved scene           |
| `delete_scene`     | Remove a saved scene from the workspace                       |
| `rename_scene`     | Rename a scene (and/or move its folder Path)                  |
| `duplicate_scene`  | Copy a scene under a new name (basis for "start from X but…") |
| `update_scene`     | Set a scene's own fade-in; `from_rig=True` (off by default) also re-records its levels from the rig |

### Diagnostics

| Tool                | Effect                                                       |
|---------------------|--------------------------------------------------------------|
| `test_dmx`          | Run an R → G → B → restore sweep to verify DMX reaches the rig |
| `get_logs`          | Read N lines of a service's systemd journal (allowlisted services) |
| `get_system_info`   | Pi-level health: CPU temp, load, memory, disk, uptime, USB, services |
| `rf_scan`           | Survey 2.4 GHz Wi-Fi for wireless-DMX interference; recommends a D-Fi channel (Pi only) |

### Cue lists (audio-synced show programming)

Cue lists are the QLab / ETC Ion "cue stack" model — an ordered list of
cues, each with an absolute timestamp. Press GO and the server fires each
cue at its time. Sync-mode only: the user runs their audio in OBS / Logic
/ etc. and presses GO at the same moment as the track starts.

| Tool                  | Effect                                                        |
|-----------------------|---------------------------------------------------------------|
| `list_cue_lists`      | List every saved cue list with runtime status                 |
| `describe_cue_list`   | Full definition + runtime status for one list                 |
| `get_active_cue_lists`| Only currently-playing lists, with elapsed time               |
| `create_cue_list`     | Build a new cue list from name + cues array                   |
| `update_cue_list`     | Rename, change description, or replace the cues array         |
| `suggest_cue_edit`    | Ask the AI to change one cue (`cue` from 1, `prompt`): the proposed cue and what changed; saves nothing |
| `delete_cue_list`     | Remove (stops playback first if running)                      |
| `go_cue_list`         | GO — start playback from the top, or from `at` ("2:30"). A running list is left alone (`already_running`) unless `restart=True` |
| `pause_cue_list`      | Pause: the look and the elapsed time hold                     |
| `resume_cue_list`     | Carry on from the paused time; re-applies the current look    |
| `seek_cue_list`       | Jump a running list to `at`, keeping it playing or paused     |
| `stop_cue_list`       | Halt playback; fixtures hold their last fired state           |
| `attach_cue_list_audio` | Attach a song: the Pi stores it and computes its waveform    |
| `detach_cue_list_audio` | Remove the song and waveform (`keep_waveform=True`: song only) |
| `list_songs`            | Songs stored on the Pi: name, length, size, the timelines and snapshots using each, disk use |
| `use_stored_song`       | Give a timeline a song already on the Pi (`song`: its file or SHA-256); shared, not copied |
| `delete_unused_songs`   | Delete stored songs nothing uses (`include_kept=True`: also those only snapshots recorded) |

**The song library** (#489). A song is stored once, by its content, and
timelines that use the same song share the file. `list_songs` shows them
with their state: `in_use`, `kept` (no timeline uses it, but a saved
snapshot recorded it, so restoring that snapshot puts it back) or `unused`.
Nothing is deleted while a timeline or snapshot uses it.

**Attaching a song over MCP** (#224). `attach_cue_list_audio(cue_list, file)`
does in one call what the timeline's **Audio → Attach…** does in a browser:
the Pi stores the song for the virtual rig and computes the waveform the
timeline draws, so a show-building agent can give each timeline its music.
MCP can't carry a binary file, so the song arrives one of three ways:

- `file="/home/riversway/music/track5.mp3"`: a file already on the Pi (copy
  it with `scp`). Paths must be under the service user's home, `/tmp`,
  `/media`, `/mnt` or `/srv`.
- `file="https://…/track5.mp3"`: a URL the Pi downloads.
- `data_base64="…"`: the bytes themselves, for short clips (10 MB by default,
  `CUE_AUDIO_BASE64_MAX_MB`).

The same checks as a browser upload apply: the format comes from the file's
content (WAV, MP3, AAC/M4A, FLAC, Ogg, WebM), at most `CUE_AUDIO_MAX_MB`
(100 MB), and it's refused if less than 256 MB would stay free. The waveform
follows the browser's rule (50 ms steps, coarser for songs over 12.5 minutes
so there are at most 15,000 buckets; 80 ms for a 20-minute track).

Decoding anything but WAV needs **ffmpeg on the Pi**. Provisioning
(`scripts/provisioning/setup.sh`) and `./lightsctl.sh control-install`
install it; on a Pi set up before this, re-run `control-install` or
`sudo apt install --no-install-recommends ffmpeg`. Without it, WAV still
works and other formats get a 501 saying so. The decode runs
inside the call: about 25 s for a 20-minute MP3 on a Pi 3. The bucketing
runs in a worker thread, not on the thread that serves requests, so other
requests keep being answered while it works.
One song decodes at a time; a second attach gets 409 until it finishes. The
MCP call waits up to 15 minutes. While it runs, the bucketing shares the CPU
with the live cue runner, so attach songs while building a show rather than
during one.

`describe_cue_list` returns an `audio` block: `attached`, `name`,
`duration_ms`/`duration`, and `on_pi`, which is `song_and_waveform` (drawn
and played), `waveform_only` (drawn, plays silently), `song_only` or `none`.

Cue stacks (#140) are the hand-fired model: numbered cues stepped through
with GO, each fading in over its own time. See [CUE_STACKS.md](CUE_STACKS.md).

| Tool                  | Effect                                                        |
|-----------------------|---------------------------------------------------------------|
| `list_cue_stacks`     | Stacks, plus the active stack's current/next cue and fade     |
| `describe_cue_stack`  | Every cue (number, look, fade/delay/follow) and the position  |
| `create_cue_stack`    | New stack from a name and cues array                          |
| `update_cue_stack`    | Rename, or replace the cues array (keep cue ids)              |
| `delete_cue_stack`    | Remove (releases it first if active)                          |
| `record_cue`          | Save the current output as a cue (new, or over a number)      |
| `cue_stack_go`        | GO to the next cue, or jump with `cue`. With `from_cue` (the cue it is on now) a repeated GO is refused with 409 |
| `cue_stack_back`      | Fade back to the previous cue. `from_cue` as for `cue_stack_go` |
| `cue_stack_release`   | Stop fades/follows and clear the position                     |

Effects (#146) run on top of the look. See [EFFECTS.md](EFFECTS.md).

| Tool             | Effect                                                         |
|------------------|----------------------------------------------------------------|
| `list_effects`   | Saved effects, which are running, tap and audio tempo          |
| `create_effect`  | Save a dimmer wave/pulse, rainbow, two-colour fade or colour cycle (`start=True` runs it) |
| `describe_effect` | One effect's settings (colours/palettes, speed, mode, seed) and whether it's running |
| `update_effect`  | Change only the settings passed; a running effect picks it up at once |
| `reshuffle_effect` | New random order and pace for each fixture of a random colour cycle |
| `tap_tempo`      | Tap on the beat; effects set to tap tempo follow it            |
| `set_effect_speed` | Every effect at ¼×, ½×, 1×, 2× or 4× its own speed (not saved) |
| `start_effect`   | Start (or restart) one                                         |
| `stop_effect`    | Stop one, or all when none is named                            |
| `delete_effect`  | Delete (stops it first)                                        |

Cue stack cues start and stop effects with `effects_start` / `effects_stop`
(see `create_cue_stack`); cue lists use the `start_effect`, `stop_effect`
and `apply_palette` actions (see `create_cue_list`). Both can start and stop
audio react: `audio_react` / `audio_react_stop` on a stack cue, or the
`audio_react` and `audio_react_stop` actions on a timeline, with the
settings `enable_audio_react` takes.

Palettes (#145) are shared presets that cue stack cues refer to by name.

| Tool              | Effect                                                            |
|-------------------|-------------------------------------------------------------------|
| `list_palettes`   | Every palette, its levels and the cues that use it                |
| `create_palette`  | Capture the live output (or given values) as a colour, intensity or full-look palette |
| `create_palettes` | Create up to 200 palettes from values in one call, all or none |
| `update_palette`  | Rename, replace the values, or re-capture (`record=True`)         |
| `apply_palette`   | Put a palette's levels on the rig now                             |
| `delete_palette`  | Delete (refused while cues use it unless `force=True`)            |

Before doors (#143): the pre-show check and show snapshots. See [PRESHOW.md](PRESHOW.md).

| Tool                    | Effect                                                      |
|-------------------------|-------------------------------------------------------------|
| `preshow_check`         | Ready or not, the problems, and every check behind it       |
| `record_fixture_walk`   | Mark a fixture pass / fail (flash it with `identify_fixture`) |
| `resume_show`           | After a restart: `check` what was interrupted, then `resume` (effects, cue lists paused where they were) or `dismiss` |
| `list_show_snapshots`   | Saved snapshots, newest first                               |
| `save_show_snapshot`    | Save the show as one snapshot (songs are recorded, not included) |
| `restore_show_snapshot` | Replace the show with a snapshot (`confirm=True`; saves the current show first) |

Each cue accepts a timestamp (`at_ms` or human-readable `at` like `"0:32.500"`,
`"32s"`, `"1:23:45"`) and an action (a scene name, a chase name, or any
`execute_lighting_action`-compatible action with parameters).

### Chase management

Chases are ordered sequences of saved scenes with per-step timing — the
time-based programming primitive. Stored as `<Function Type="Chaser">`
in the workspace XML, played back via QLC+'s native chase engine.

| Tool              | Effect                                                        |
|-------------------|---------------------------------------------------------------|
| `list_chases`     | List all chases in the workspace                              |
| `describe_chase`  | Return a chase's full step list with resolved scene names     |
| `create_chase`    | Build a chase from a name + ordered list of scene references  |
| `delete_chase`    | Remove a chase from the workspace                             |
| `start_chase`     | Begin playback (loops forever unless run_order is SingleShot) |
| `stop_chase`      | Halt playback; fixtures hold their current state              |

### Audio reactivity

Needs a USB mic on the Pi; see [AUDIO_REACTIVE.md](AUDIO_REACTIVE.md).

| Tool                    | Effect                                                  |
|-------------------------|---------------------------------------------------------|
| `get_audio_state`       | Mic state, BPM, loudness, last hit kind, running effect |
| `enable_audio_react`    | Start the mic with `flash` (on `any`/`kick`/`snare` hits, fading back over `decay_ms`, smoothly or with `decay_style: "vibrate"` so hits shimmer out, optionally riding strobe channels) `amplitude` (colour follows loudness) or `spectrum` (low/mid/high bands to fixtures, automatic or by `bands`), optionally on some groups |
| `disable_audio_react`   | Stop the mic and effect; restores the look from before  |
| `set_audio_sensitivity` | Change the noise gate without restarting                |

### Workspaces

Each workspace is a separate `.qxw` with its own fixtures, scenes, groups and
last-look snapshot (v2.16.0).

| Tool                    | Effect                                                  |
|-------------------------|---------------------------------------------------------|
| `list_workspaces`       | List workspace files on the Pi, active one flagged      |
| `get_current_workspace` | Name and path of the active workspace                   |
| `load_workspace`        | Switch the active workspace (restarts QLC+, so the lights blink) |
| `create_workspace`      | New workspace, empty or copied from an existing one     |
| `delete_workspace`      | Delete a workspace permanently (refuses the active one) |

### Resources

| URI                  | Payload                                                      |
|----------------------|--------------------------------------------------------------|
| `lights://workspace` | One-shot dump: status + fixtures + groups + scenes + templates |

Useful for an LLM to load at the start of a session and avoid many discovery
calls.

## Configuration

Env vars (set in `/home/<user>/mcp-server/.env`, loaded by the systemd unit):

| Variable           | Default                 | Notes                                         |
|--------------------|-------------------------|-----------------------------------------------|
| `CONTROL_URL`      | `http://localhost:5000` | Flask backend URL                             |
| `MCP_HOST`         | *(empty)*               | Bind address; empty = all interfaces, IPv4+IPv6 |
| `MCP_PORT`         | `5001`                  | Listen port                                   |
| `MCP_PATH`         | `/mcp`                  | Streamable HTTP mount path                    |
| `LIGHTS_PASSWORD`  | _(unset)_               | When set, `/mcp` requires `Authorization: Bearer <LIGHTS_PASSWORD>`, and the server sends the same header to Flask. Must match the control server's value |
| `MCP_BEARER_TOKEN` | _(unset)_               | Fallback `/mcp` token for older installs without `LIGHTS_PASSWORD`; not sent to Flask |
| `MCP_HTTP_TIMEOUT` | `30`                    | Seconds for upstream Flask calls              |
| `LIGHTS_ALLOWED_HOSTS` | _(unset)_           | Extra host names `/mcp` answers to, comma-separated; `*` turns the check off. `PI_HOST`, `PI_HOSTNAME` and `TAILSCALE_HOST` are added too |

## Client Wiring

### Claude Desktop / Cursor

```json
{
  "mcpServers": {
    "qlc-lights": {
      "url": "http://lights.local:5001/mcp"
    }
  }
}
```

### Agent skill

Pair the endpoint with the [`lights-pi` Agent Skill](../skills/lights-pi/SKILL.md) so the
agent knows how to use these tools (discover first, blackout as the safe stop, lighting
craft). Install steps: [skills/README.md](../skills/README.md).

### MCP Inspector

```bash
npx @modelcontextprotocol/inspector http://lights.local:5001/mcp
```

### Custom client (Python SDK)

```python
from mcp.client.streamable_http import streamablehttp_client
from mcp import ClientSession

async with streamablehttp_client("http://lights.local:5001/mcp") as (r, w, _):
    async with ClientSession(r, w) as s:
        await s.initialize()
        tools = await s.list_tools()
        result = await s.call_tool("adjust_color", {"color": "warm", "intensity": "70%"})
```

## Lifecycle

```bash
./lightsctl.sh mcp-install     # provision venv, copy code, install + start systemd
./lightsctl.sh mcp-status      # systemctl status lighting-mcp.service
./lightsctl.sh mcp-logs        # journalctl -u lighting-mcp.service -n 50
./lightsctl.sh mcp-restart     # restart after .env or code changes
./lightsctl.sh mcp-uninstall   # disable, remove unit, drop firewall rule
```

## Auth

Set `LIGHTS_PASSWORD` (issue #25 — same shared secret the control server's
web login uses) and every request to `/mcp` must carry a matching
`Authorization: Bearer <LIGHTS_PASSWORD>` header, enforced by an ASGI
middleware wrapping `mcp.streamable_http_app()`. Requests without the header,
or with the wrong token, get `401`. Unset `LIGHTS_PASSWORD` (and
`MCP_BEARER_TOKEN`, kept as a fallback for older installs) means the endpoint
stays open — LAN-only deployments don't need to opt in.

In every mode, password or not, the server answers only to local-network
host names, by the same rule as the control server: IP addresses,
`localhost`, names without a dot, names ending in `.local`, `.lan`,
`.home`, `.home.arpa`, `.internal`, `.localdomain` or `.ts.net`, and the
names in `LIGHTS_ALLOWED_HOSTS`, `PI_HOST`, `PI_HOSTNAME` and
`TAILSCALE_HOST`. Any other `Host` gets `421` before the token is checked,
which stops a web page pointing its own domain at the Pi (DNS rebinding).
If clients reach `/mcp` through a public domain of your own, add it to
`LIGHTS_ALLOWED_HOSTS` in `~/mcp-server/.env`.

The same password also protects the control server, which gates every
`/api` route once it's set. The MCP server has no browser session, so it
sends `Authorization: Bearer <LIGHTS_PASSWORD>` on every call to Flask, and
Flask accepts that header (constant-time compare) as well as the login
cookie (#171). Wrong bearer tokens count toward the login form's per-IP
lockout (5 failures in 60 s, then `429` with `Retry-After`). Visitors
coming through Tailscale HTTPS are counted by their own address (from
`X-Forwarded-For`), so a browser locked out over HTTPS doesn't lock out the
MCP server, which also connects from 127.0.0.1. Two things follow:

- **Set the same `LIGHTS_PASSWORD` in both `.env` files**
  (`~/control-server/.env` and `~/mcp-server/.env`), then restart both
  services; `./lightsctl.sh set-password` does all of that. If the
  control server has a password and the MCP server doesn't, every tool
  returns `success: false` with `status_code: 401`.
- `MCP_BEARER_TOKEN` only guards `/mcp`. It is never sent to the control
  server, so it can't stand in for `LIGHTS_PASSWORD` there.

The in-app chat agent calls the same routes through Flask's test client and
authenticates with the same header, so chat tools keep working with a
password set. With a password set, Chat never gets the six admin and raw
DMX tools listed above, whatever its tools setting says.

FastMCP also supports a full OAuth provider — overkill for a LAN rig, but the
right choice if the endpoint is ever exposed off-network through the
nginx/stunnel TLS proxy.

## Failure Modes

- **Flask backend down**: MCP tool calls return `{success: false, error: ...}`
  with the upstream status code surfaced. The systemd `Wants=` ordering means
  the MCP service may briefly start before Flask is ready on boot; calls
  retry implicitly on next invocation.
- **MCP server crash**: systemd restarts it (`Restart=always, RestartSec=10`).
  No state is lost — discovery refetches and live channel state lives in QLC+.
- **Client disconnects mid-stream**: Streamable HTTP cleanly terminates the
  session; the next initialize re-establishes.
