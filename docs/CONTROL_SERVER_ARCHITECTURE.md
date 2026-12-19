# Control Server Architecture

The Flask app at `control-server/app.py` runs as `lighting-control.service` on
the Pi and serves both the live UI and a JSON API at port `5000`. It sits
between user input (browser, voice, AI chat) and QLC+'s WebSocket on port
`9999`.

```
Browser/voice          Flask routes              persistent WebSocket
  ─────────► /api/command ─────► interpret_command ──┐
             /api/scenes/<id>/activate   │           │
             /api/groups/...             ▼           ▼
             /api/channel              execute_lighting_action
             /api/channel_values         │           │
                                         ▼           │
                                 set_channel_values ─┤
                                 fade_brightness    ─┤
                                 apply_color_live   ─┤
                                                     ▼
                                          ┌─────────────────────┐
                                          │  _qlc_run(coro)     │
                                          │  (run on dedicated  │
                                          │   asyncio loop      │
                                          │   in worker thread) │
                                          └──────────┬──────────┘
                                                     ▼
                                          single persistent WS
                                          ws://localhost:9999/qlcplusWS
                                                     ▼
                                                  QLC+ engine
                                                     ▼
                                                ENTTEC USB
                                                     ▼
                                               DMX fixtures
```

## Run Model: gunicorn + eventlet (issue #47)

In production, `lighting-control.service` runs the app under gunicorn's
eventlet worker instead of Werkzeug's dev server:

```
gunicorn -k eventlet -w 1 -b 0.0.0.0:$CONTROL_PORT -c gunicorn.conf.py app:app
```

- **`-w 1` is mandatory**, not a tuning choice — the QLC+ WebSocket
  (`_qlc_run`, below) is a single-writer surface. A second worker would open
  a second WS connection and duplicate every background thread
  (boot-restore, audio subscription).
- Startup side effects (starting the QLC+ loop, boot-restoring state,
  subscribing to audio, compiling the page templates and compressing the
  control page so the first visitor doesn't stall the worker) live in
  `init_runtime()` in `app.py`, called once
  from gunicorn's `post_worker_init` hook in `control-server/gunicorn.conf.py`
  — i.e. after eventlet's monkey-patching has happened inside the forked
  worker. `preload_app` is `False` so each worker imports (and patches)
  `app.py` itself rather than inheriting an unpatched import from the master.
- The `_qlc_loop` background thread and the blocking wait in `_qlc_run` both
  route through eventlet's *original*, pre-monkey-patch `threading` module
  (via `eventlet.patcher.original("threading")`) and `eventlet.tpool.execute`
  — see the comment block above `_qlc_loop` in `app.py` for why: eventlet's
  green `threading.Event`/`Future` primitives don't signal correctly across
  the boundary between a genuine OS thread (the asyncio loop) and the
  eventlet hub. Since v2.16.2 the QLC+ thread touches no green primitive at
  all: results come back through a native event, and logging and SSE
  publishing are handed to the hub. After 3 consecutive QLC+ call timeouts
  the link is probed and, if dead, replaced (`qlc_loop_restarted` in the
  log). `/healthz` reports `qlc_bridge_ok`, `qlc_consecutive_timeouts` and
  `qlc_loop_restarts`, and returns 503 while calls are stalling.
  `tests/_eventlet_stress.py` exercises this under a real monkey-patch.
- Cue stack fades (#140) run as one task on the QLC+ loop, like the audio
  effects: each GO cancels the running task and starts a new one that reads
  live levels, writes ~25 frames a second and runs any follow. It hands state
  publishing and the next cue's GO to the hub with `_call_on_hub()`. On the
  hub, a stack move (GO, Back, jump, release, a follow) holds
  `_stack_move_lock` from reading the position to starting its fade, so two
  that overlap run one after the other (#454); the fade itself is outside it,
  and the loop thread never takes it. A full blackout doesn't take it either
  (it must never wait): it bumps `_blackout_seq`, and a move that sees the
  count change skips its fade and blacks out again, while a GO that was
  waiting for the lock is dropped with 409 (#457). The
  `stack` scenario in `tests/_eventlet_stress.py` drives it under a real patch.
- Other native threads follow the same rule. Microphone capture
  (`audio_engine.py`) and rtmidi's callback thread (`midi_engine.py`) only
  hand work to the hub with `_call_on_hub()`. For MIDI, fader messages are
  coalesced on the way: the hub applies the newest value per control, so a
  fader sweep costs one QLC+ write per hub pass rather than one per message.
- Deferred work that waits on QLC+ goes to a hub lane rather than the drainer
  (#412): `_call_on_hub_in_order(lane, fn, ...)` runs it on that lane's own
  greenlet, in order, while the drainer and other lanes carry on. Each timed
  cue list has a lane for its cues, and MIDI, cue stack follows and effect
  fade-outs have one each. Before this, one cue waiting on a slow QLC+ held up
  every MIDI message, event and other list's cue queued behind it. A lane
  never drops a call (a lost note-off, stop or blackout is worse than a late
  one); `hub_lane_deep` in the log says one has fallen `HUB_LANE_DEEP` calls
  behind. A list's queued cues are skipped once its run is stopped, and a
  stack timeline's follow goes through that list's lane, so it runs after
  the timeline's last cues. The `slowqlc` stress scenario covers it.
- Files read on every poll are parsed once per version of the file (its
  path, inode, modification time and size), since the one worker answers
  every Show mode, Console and Stage poll. `_workspace_root()` keeps the
  workspace XML and `get_workspace_fixtures()` the fixture list built from
  it (copied per call). `_store_view()` keeps `cue_lists.json`,
  `cue_stacks.json` and `rehearsal_marks.json` for the read-only routes
  (`_cue_lists_view()`, `_find_cue_list_ro()`, `_cue_stacks_view()`,
  `_find_cue_stack_ro()`, `_rehearsal_marks_view()`): those share one object
  and must never change it. Code that edits a store parses its own copy
  (`_load_cue_lists()`, `_find_cue_stack()`, ...) and its `_save_*` drops the
  cached view. A file written by anything else, a snapshot restore included,
  is replaced or changes size or time, so the next read parses it again. No
  lock: the store views are never reached from the QLC+ loop thread, and the
  workspace caches only swap a module-level tuple, which touches no green
  primitive.
- The fixture library index (every `.qxf` QLC+ ships: 1,700 files, ~2 s on
  the Pi 3) is built and reloaded in the thread pool, never on the hub
  (#438). `fixture_definitions` runs its scans, and anything that waits for
  the lock a scan holds, through `_off_hub()`, and takes a native lock from
  `use_threading()`. `init_runtime()` starts the build in the background, so
  the first cue after a restart finds it ready. The `fixtures` stress
  scenario covers it.
- The diagnostics summary's gatherer (`GET /api/diagnostics/summary`) is a
  green timer that hands each pass to the thread pool (`_run_blocking`). In
  the pool, commands go through `_execute_command_native`, which uses the
  unpatched `subprocess` (the green one waits on a hub that a pool thread
  doesn't run), via `HOST.with_runner()`. The pass doesn't log, queue or
  take the app's locks, and returns its errors as data for the hub to log
  (the unpatched `subprocess` still calls the patched `time.sleep` and
  `threading.Lock` internally, which from a pool thread just block that
  thread). Services are
  one `systemctl show` for every unit (`HOST.unit_states()`). The route only
  reads the last result, so polling it costs nothing extra. The `summary`
  stress scenario runs every command for 100 ms and checks none runs on the
  hub's thread. The tiers and the restart count's hour run on a monotonic
  clock (`_diag_summary_clock`), because a Pi 3 has no real-time clock and
  its wall clock can jump months when NTP sets it; the next pass then moves
  each signal's `since` and the `checked_at` times by the size of the jump.
- Local dev (`python app.py`) is unaffected — it still runs via
  `socketio.run(...)`, calling the same `init_runtime()` directly instead of
  through a gunicorn hook.
- `scripts/deploy.sh` does not reinstall the systemd unit, so switching an
  already-provisioned Pi to gunicorn requires one manual re-run of
  `./lightsctl.sh control-install` followed by `sudo systemctl restart
  lighting-control` (install uses `systemctl start`, a no-op on a running
  unit) to pick up the new `ExecStart`.
- `scripts/deploy.sh` waits for `/healthz` before reporting success. It
  reads `CONTROL_PORT`, `QLC_PORT` and `MCP_PORT` from the environment or
  `.env` (defaults 5000, 9999, 5001), as the service installers do. The Pi
  runs Raspberry Pi OS trixie with Python 3.13, which CI also tests.

## Host Layer

Everything that depends on the machine goes through one object, `HOST`
(`control-server/host.py`): restarting QLC+, reading logs, and the health
facts behind Diagnostics and the pre-show check. `app.py` holds no
`systemctl`, `journalctl`, `vcgencmd`, `nmcli` or `/proc` access of its own
(a test enforces it). A host runs commands and reads files; `app.py` and the
pure modules decide what the output means.

| Host | When | What it does |
|---|---|---|
| `PiHost` | Default | systemd, journalctl and the Pi's tools. With QLC+ on another machine (`QLC_HOST`), only the status check works, over SSH. |
| `MockHost` | `MOCK_DMX=1` | Runs no commands. QLC+ is always "running" and a restart only counts itself. |
| `DesktopHost` | `LIGHTS_HOST=desktop` | macOS or Linux with no QLC+ service: the server runs QLC+ as its own child (below). |

`LIGHTS_HOST=pi|mock|desktop` overrides the choice, for example to see the
Pi's UI on a laptop with mock DMX.

`GET /api/status` reports `host`, `capabilities` (`qlc_restart`, `logs`,
`pi_health`, `rf_scan`) and `log_sources`. The UI hides panels marked
`data-capability="…"` when the host can't do them.

A new machine-specific operation is a method on `Host` that answers
"unavailable" by default, then an override on the hosts that can do it.

### Data directory

`data_paths.py` says where data lives: `LIGHTS_DATA_DIR`, else `~/.qlcplus`
([OPERATIONS.md](OPERATIONS.md#data-directory)). A new store uses
`data_path("name.json")`, or sits next to the workspace in `WORKSPACE_DIR`
(a test fails if a module spells out `.qlcplus` itself). Paths written as
`~/.qlcplus/…` in this file mean that directory.

### Desktop host

```bash
cd control-server && LIGHTS_HOST=desktop python serve.py
```

`serve.py` listens on `127.0.0.1` on a free port unless `--host` / `--port`
say otherwise, and prints `READY port=<n>` once it is up. It refuses any other
address unless `LIGHTS_PASSWORD` is set. SIGTERM, SIGINT and SIGHUP stop it
and QLC+.

`desktop_host.py` starts QLC+ with `--nogui --nowm --web --web-auth` on a
free port (never 9999), with a password file written afresh each start (mode
0600), and sends that login on the WebSocket and `/loadProject`. It also passes
`--web-bind 127.0.0.1`, which stock QLC+ ignores: it listens on every
interface, so the password is what keeps others out. The module docstring
lists the settings (`QLC_BIN`, `QLC_PORT`, log and run directories).

QLC+ runs with `HOME` set to `home/` in its run directory, so it never reads
or changes the user's own QLC+ folders. Before each start the server's custom
fixture definitions (`fixture_definitions.USER_FIXTURE_DIR`) are copied to
where QLC+ looks under that home (`.qlcplus/fixtures` on Linux,
`Library/Application Support/QLC+/Fixtures` on macOS). On macOS its settings
still live in the shared `org.qlcplus` preferences domain, which `HOME`
doesn't move.

QLC+ carries on with no web server when its port is taken, and on macOS a
QLC+ on `*:<port>` and ours on `127.0.0.1:<port>` can both bind. So before a
start the host checks that nothing answers on the port, and once QLC+ is up,
that the listening process is its child (psutil, else `lsof`). Either way it
moves to a free port and the server follows (`port_moved`).

`qlc_process.py` supervises the child:

| Event | What happens |
|---|---|
| QLC+ exits | Started again after 1, 2, 5, then 10 s. The last look is restored and the UI says so. |
| Five restarts in five minutes | No more tries; the UI says QLC+ keeps stopping. |
| QLC+ stops answering | The same watchdog as on the Pi, which kills and restarts it. |
| `restart_qlc()` (workspace switch, snapshot restore) | The workspace is loaded through `/loadProject`, one load at a time. A restart instead if the load fails, if QLC+ stops listening after it, or if the custom fixtures changed (QLC+ reads them only on start). After a load the server resets each simple-desk universe (`sdResetUniverse`), or later channel writes wouldn't reach the output (#420). |
| The server stops | SIGTERM, then SIGKILL after 3 s. |
| A QLC+ left by a crashed server | Stopped on the next start (pid file, and its command line must be ours). |

On macOS, `caffeinate` holds off idle sleep while the server runs. A closed
lid on battery still sleeps.

A QLC+ you run yourself with `--web-auth` also works with the Pi host: set
`QLC_WEB_USER` and `QLC_WEB_PASSWORD`.

## DMX Output

### Output mode

`LIGHTS_OUTPUT=live|preview`, read at start-up (default `live`). Anything
else stops the server: a mistyped `preview` must not light a rig.

In **preview** no DMX leaves the machine. Scenes, cue lists, chases, effects,
audio react, the virtual rig and AI all work as usual.

- `POST /api/output/patch` answers 409.
- The UI and `/show` say "Preview: DMX output is off". `LIGHTS_OUTPUT_NOTE`
  adds a sentence to the main UI's banner and `LIGHTS_OUTPUT_LINK` an http(s)
  link. `/api/status` carries the mode, note and link as `output`.
- The saved workspace keeps its patch. How QLC+ is kept unpatched depends on
  who starts it:

| Host | How |
|---|---|
| Desktop | QLC+ opens, and reloads, a copy of the workspace with every output and feedback patch removed (`qlc/preview.qxw`). |
| Pi, or a QLC+ you run | The server unpatches every universe over the WebSocket as soon as it connects, ahead of any other command, and reconnects when QLC+ restarts. |

Limits:

- A QLC+ that starts on its own (the Pi's systemd service) is patched from
  its start until the server connects, a second or two. It starts dark.
- QLC+ restores the patch it last used for a moment while it starts, before it
  opens a workspace.
- Preview stops this server patching outputs. Someone using QLC+'s own web
  page can still do it.
- The first `live` start after preview on a Pi restarts `qlcplus-web`, so it
  loads the workspace's patch again (restart a QLC+ you run yourself). A
  workspace with no saved output relied on the patch QLC+ remembered, which
  preview cleared: patch it again.

### Output patch

A patch is saved as `<Output Plugin="…" UID="…" Line="…">` under the universe
in the workspace's `InputOutputMap`. QLC+ numbers output lines in the order it
finds them, which changes between plugs, so the numbers always come from QLC+'s
`/config` page (parsed in `output_patch.py`) and the line's name is saved as
`UID`, which QLC+ matches first when it loads. Universes count from 0.

`POST /api/output/patch` bodies:

```jsonc
{"universe": 0, "plugin": "DMX USB", "line": 0}     // or "name": "<line name>"
{"universe": 0, "serial": "EN123456"}               // the USB interface with this serial
{"universe": 1, "plugin": "ArtNet", "line": 0,
 "parameters": {"outputIP": "2.0.0.5", "outputUni": 0}}
{"universe": 0, "plugin": null}                     // unpatch
```

The universe ends up with that one output. Leave `parameters` out and any saved
for that output are kept; send `{}` to clear them. With none to set or clear,
the patch is applied to the running QLC+ with
`QLC+IO|OUTPUT|<universe>|<plugin>|<line>`. QLC+ has no command for plugin
parameters, so otherwise the workspace is saved and QLC+ loads it again
(`restart_qlc()`: a service restart on a Pi). ArtNet takes
`outputIP`, `outputUni` and `transmitMode`; E1.31 takes `multicast`,
`mcastIP`, `mcastFullIP`, `ucastIP`, `ucastPort`, `universe`, `transmitMode`
and `priority`.

An ENTTEC DMX USB Pro gives QLC+ its widget serial number, which need not be
the USB serial. A `serial` that matches no line is taken to mean the DMX USB
line when there is only one.

### Finding interfaces

`GET /api/output/interfaces` lists FTDI USB adapters (vendor `0403`), which
covers the ENTTEC DMX USB Pro and most others, from pyserial's `list_ports`
and, on a Pi, sysfs (QLC+ takes the adapter away from the serial driver while
it has it open). `POST /api/output/artnet/scan` (`timeout_s` 0.2–5, default
1.5) broadcasts an ArtPoll on UDP 6454 from each interface and lists the nodes
that answer, with the universes they output. Neither says what QLC+ can drive:
`GET /api/output/lines` does. sACN receivers can't be discovered.

## Why a Single Persistent WebSocket

QLC+ 4.14.x has a hard cap (~50) on simultaneous WebSocket clients. Earlier
versions of this server opened a new connection for every send and called
`transport.abort()` to close it. That works for a few requests, then breaks.

The reason: `transport.abort()` discards the connection without sending a
TCP `FIN`. When QLC+ closes its end of the connection, the local socket sits
in `CLOSE_WAIT` until Python's garbage collector eventually runs the socket's
`__del__`. Under load, sockets accumulate in `CLOSE_WAIT` faster than they
clean up, and once we hit 50 the QLC+ accept queue fills, every new handshake
silently times out, and "Failed to apply scene via WebSocket" errors begin.

The current architecture avoids this entirely: **one WebSocket, opened once,
held for the lifetime of the process**. Reconnection happens lazily only when
the existing connection is verifiably dead (the reader task exited).

### Implementation Details

- A daemon thread runs `_qlc_loop`, a dedicated `asyncio` event loop. The
  WebSocket lives on this loop because `websockets.WebSocketClientProtocol`
  is bound to whichever loop created it.
- `_qlc_ws` is the global connection reference, guarded by `_qlc_ws_lock`.
- `_ensure_qlc_ws()` opens the connection if missing or closed. Before
  opening a fresh one it explicitly `await ws.close()`s the old one (with a
  1s timeout) so the underlying TCP socket is properly torn down.
- `_qlc_reader(ws)` continuously drains incoming messages. When QLC+ sends an
  unsolicited `getChannelsValues` reply, the reader matches it against any
  pending request waiting via `_qlc_pending_responses`. When the reader exits
  (connection drop, error), it explicitly closes the socket and clears
  `_qlc_ws` so the next caller reconnects.
- Flask request handlers call `_qlc_run(coro, timeout=N)` to dispatch
  coroutines onto the QLC+ loop. Internally that uses
  `asyncio.run_coroutine_threadsafe`.
- `set_channel_values()`, `_fade_brightness_async()`, and
  `_fetch_channel_values()` all share the same persistent connection,
  serialized by the lock.

### Health Reporting

`GET /api/status` reports `qlc_ws.ok = True` only when the persistent
WebSocket is currently open. It does **not** open a fresh TCP probe — under
load QLC+ may not accept new TCP connections within a tight timeout even
though the existing WebSocket is functioning fine.

## Observability

### Structured Logging

The server uses [`structlog`](https://www.structlog.org/) for structured
logging. Two environment variables control output:

| Variable | Default | Values |
|---|---|---|
| `LOG_FORMAT` | `json` | `json` — JSON lines for journald/prod; `console` — human-readable for local dev |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |

Standard fields on log events:

- `event` — the log event name (e.g. `scene_activated`, `chase_started`, `qlc_ws_connected`)
- `source` — origin of the action: `web` (HTTP routes), `cue` (cue-list playback)
- `scene` / `chase` / `chase_id` — for scene/chase events
- `timestamp` — ISO-8601, added automatically by structlog

In production, `journalctl -u lighting-control -f` emits JSON lines parseable
by any log aggregator. Set `LOG_FORMAT=console` in `.env` for dev.

Per-frame DMX sends are logged at `DEBUG` level (`event: dmx_frame`). Enable
with `LOG_LEVEL=DEBUG` — expect high volume on any scene with animation.

### Deep Health Endpoint

`GET /healthz` checks every critical subsystem and returns JSON:

```json
{
  "flask": true,
  "qlc_ws": true,
  "dmx_device": "/dev/ttyUSB0",
  "last_dmx_write_age_s": 3.2,
  "workspace_loaded": true
}
```

HTTP 200 if all critical checks pass; **503** if any are red.

| Field | Green condition |
|---|---|
| `flask` | Always `true` — if the response arrives, Flask is up |
| `qlc_ws` | Persistent WebSocket to QLC+ is open and not closed |
| `dmx_device` | A `/dev/ttyUSB*` or `/dev/ttyACM*` device is present **and readable** |
| `last_dmx_write_age_s` | Seconds since the last DMX frame; `null` if no writes yet |
| `workspace_loaded` | Workspace `.qxw` file exists and parses as valid XML |

`dmx_device` and `last_dmx_write_age_s` are informational only — they do not
affect the HTTP status code. `qlc_ws` and `workspace_loaded` are the critical
checks that drive the 200/503 response.

Use with external monitors (Uptime Kuma, Healthchecks.io):

```
curl -sf http://lights.local:5000/healthz | jq
```

### Support bundle

`POST /api/diagnostics/support_bundle` answers with a zip for a bug report
(Settings → Diagnostics; contents in [TROUBLESHOOTING.md](TROUBLESHOOTING.md)).

- **What goes in is a list.** `support_bundle.py` (pure) copies named fields
  into each JSON file, so something new in a report stays out until it is
  named there. Of the server's JSON log lines only the fields in
  `redact.LOG_KEYS` are kept; others appear by name under `omitted`. Add a
  new log field there only if it can never hold a secret or what a user typed.
- **What's free text is redacted.** `redact.py` (pure) strikes every value of
  a secret-named setting in the environment and the `.env` files (read for
  that only), then anything shaped like a secret. A short or numeric value is
  struck only as a whole word or number.
- **A show snapshot stays restorable.** Its files lose only the server's own
  secrets that can't be show data (8 characters or more, not a number or a
  single word), whole. A changed member must parse to the same JSON keys and
  numbers, or the same XML elements and attribute names, or the snapshot is
  left out.
- **It stays out of a show's way.** The hub copies what is already in memory;
  commands, files, redaction and zipping run in the thread pool, with the
  unpatched `subprocess` and no green primitive, as for the summary. It is
  bounded (24 MB before compression, 60 s to start its last part, one at a
  time: 429) and runs no pre-show check, DMX read-back, Wi-Fi scan or QLC+
  request. The `bundle` stress scenario covers it.
- Access is the same as the log routes: the shared password when one is set.
  It is a POST, so another site's page can't start one.

## Fixture Definition Parsing

`control-server/fixture_definitions.py` reads `.qxf` files from the folders
QLC+ itself uses and resolves a **semantic role** for each channel:

| | QLC+'s library | Your own definitions (these win) |
|---|---|---|
| Linux, Pi | `/usr/share/qlcplus/fixtures/` | `~/.qlcplus/fixtures/` |
| macOS | `QLC+.app/Contents/Resources/Fixtures/` | `~/Library/Application Support/QLC+/Fixtures/` |
| Windows | not searched | `~/QLC+/Fixtures/` |

`QLC_SYSTEM_FIXTURE_DIR` and `QLC_USER_FIXTURE_DIR` override them. The role
lookup precedence is:

1. `<Channel Preset="...">` attribute (e.g. `IntensityRed`, `IntensityAmber`,
   `IntensityMasterDimmer`, `ColourMacro`, `ShutterStrobeSlowFast`).
2. `<Colour>` subtag (e.g. `White` is split into `warm` / `cool` based on
   the channel name; `Amber` → `amber`; `UV` → `uv`).
3. Exact channel name match (e.g. `Master Dimmer`, `Warm White`).
4. Group-based classification (`Intensity` → `dimmer`, `Shutter` → `strobe`,
   `Colour` → `macro`).
5. Fuzzy substring match — only applied for `Intensity`-group channels and
   channels with no explicit group, to avoid falsely matching configuration
   knobs (Speed, Maintenance, Effect groups always return `None`).

The result is a list of `FixtureChannel` objects per `FixtureMode`, each with
`offset`, `name`, `preset`, `group`, `colour`, and `role`.

### Editing Definitions

Settings → **Fixture profiles** edits the `.qxf` files in the user folder.

- `qxf.py` is the model: everything in a definition, read and written in
  QLC+'s own layout, so a file QLC+ wrote comes back byte for byte.
  `validate()` applies QLC+'s schema and rejects what its loader would
  silently drop (overlapping ranges, unknown groups, missing mode channels,
  a colour Qt's `QColor` can't read, text where a frequency goes). It warns
  about what QLC+ reads differently or never uses: a colour written other
  than `#rrggbb` (QLC+ saves it as that), a head listing a channel twice, an
  alias for a mode the channel isn't in. `qxf.RESOURCES` says what each
  capability preset keeps in `Res1`/`Res2` (colours, a gobo image,
  frequencies or prism faces).
- `fixture_profiles.py` holds the file rules. A replaced or deleted file is
  kept as `<name>.qxf.bak`; a request can only name a file that is listed.
  Restoring swaps the `.bak` back in and keeps the file it replaces as the
  new `.bak`, so a restore can be undone; a deleted profile is listed as
  deleted until it is restored.
- `ofl.py` searches the [Open Fixture Library](https://open-fixture-library.org/)
  (`POST /api/v1/get-search-results`) and fetches a fixture's QLC+ export
  (`/<manufacturer>/<fixture>.qlcplus_4.12.2`). The server goes out to the
  internet only when the user searches or imports, with short timeouts and a
  generic User-Agent; an import then takes the same path as an uploaded file.
- `static/js/fixture_model.js` keeps modes, heads and aliases in step as
  channels are renamed, removed and reordered, and holds the editor's other
  edits: heads as channel lists ("1–4, 9"), `ActsOn`, a mode's own physical
  data, capability resources and aliases.

Saving re-reads the user folder at once, so channel labels and roles follow.
QLC+ reads definitions only when it starts: `POST /api/fixture_profiles/apply`
restarts it (the last look is put back afterwards).

The **live test** (`/api/fixture_test`) drives one channel of a patched
fixture. It writes to QLC+ without going through `set_channel_values()`, so
the looks under effects and cue fades don't change, and puts the old level
back on release unless something else has set the channel since. A blackout
drops the test, and a browser that disappears is released after
`CHANNEL_TEST_LEASE_S` (20 s) without a keepalive.

### How the Control Server Uses Roles

- `_fixture_roles(fixture)` maps role names to channel offsets:
  `{"dimmer": 0, "warm": 1, "cool": 2, "amber": 3, "brightness": [0]}`.
- `apply_color_live()` writes color preset values for matching color roles
  and explicitly zeros every other channel that isn't a color/dimmer/motion
  channel — so leftover macro/strobe/program state from a previous scene
  never bleeds into the new one.
- `fade_brightness_live()` operates only on the offsets in
  `roles["brightness"]` (the dedicated dimmer when present, otherwise all
  RGB-ish channels).

### How AI Scene Generation Uses Roles

`scene_gen.inventory()` uses the same parser to emit enriched JSON for the AI
prompt (`scripts/lib/extract_fixtures.py` is its command line). Each fixture in
the prompt includes its full `channel_info` array — name, role, preset, group,
colour, and absolute DMX channel number. The system prompt in `scene_gen.py`
instructs the LLM to:

- Pick channels by **role**, not by guessing offsets
- Never write to channels with `role: null` (configuration knobs)
- Mix warm/cool/amber on fixtures that lack RGB (e.g. SlimPAR Pro W)
- Set `macro` and `strobe` to 0 for static colored scenes

This is what stopped the AI from accidentally triggering the strobe channel
on the SlimPAR Pro W when asked for "soft warm light".

On the Pi, `generate_scene` asks the AI from the server process
(`_generate_scene_xml`). `lightsctl.sh generate-scene` and `group-scene` run
`scene_gen.py`, which asks the server (`POST /api/ai/scene`) so the same
providers answer, and calls the provider in `.env` itself when no server is
there. With no AI set up at all, whole-rig generation uses the offline mock.

Templates and the mock are `scene_templates.py`, which the server calls
in-process and `lightsctl.sh` runs as a script. `tests/golden/scenes/` pins
them, the prompts and the parsed replies.

The server runs without `lightsctl.sh`. It calls it only when QLC+'s files are
on another machine (a workstation checkout with `QLC_HOST`), to build the scene
and deploy it over SSH.

## AI providers

Every AI call (`command`, `summary`, `chat`, `cue_edit`, `scene`) walks a
provider chain. `ai_providers.py` is the pure half: the providers, the order,
what counts as a failure worth passing on, and the two wire formats.
`app.py` does the HTTP (`_ai_post`), the tool loops and the circuit breaker.
The chain is `AI_PROVIDER` / `AI_PROVIDER_FAILOVER`, with any provider an
extension registered ahead of it; see
[EXTENSIONS.md](EXTENSIONS.md#ai-providers) for the rules.

These are blocking HTTP calls on the hub side. Never make one from the QLC+
loop thread. A cue that runs `generate_scene` holds the thread that runs cue
actions while it waits (30 s at most), which is why the pre-show check warns
about such cues and offers to turn each into a saved scene
(`POST /api/cue_lists/<id>/cues/<index>/save_as_scene`).

Claude models that refuse forced tool use are sent `tool_choice: auto`.
Token usage is logged at debug level (`ai_usage`).

## API Surface

Every core `/api/` route that takes a body takes a JSON object. A body that
doesn't parse, or is an array, a string or `null`, gets a 400 before the
handler runs; so does a text field (a name, a path) sent as another type.
Extension routes under `/api/ext/` read their own bodies.

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/` | Live control UI. Rendered per request; the gzipped copy is kept per version (ETag, `no-cache`, 304 when unchanged) and made at startup |
| POST | `/api/command` | AI natural-language command (interprets, then dispatches) |
| POST | `/api/action` | Structured action dispatch — skips the AI interpreter (used by the MCP server) |
| GET | `/api/status` | Multi-service health JSON |
| GET | `/api/output` | Output mode (`mode`, `note`, `link`) and the patch saved in the workspace |
| GET | `/api/output/lines` | QLC+'s output plugins and lines, and what each universe goes to now |
| GET | `/api/output/interfaces` | USB DMX adapters plugged into this machine |
| POST | `/api/output/artnet/scan` | Art-Net nodes that answer an ArtPoll (`timeout_s`) |
| POST | `/api/output/patch` | Patch or unpatch a universe, in QLC+ and the workspace; 409 in preview |
| GET | `/api/templates` | List built-in scene templates |
| GET | `/api/scenes` | List Engine scenes from workspace |
| GET | `/api/scenes/active` | The scene last activated (`{"scene": {"id", "name"}}` or null); cleared by a full blackout, a workspace switch or a QLC+ restart |
| GET | `/api/scenes/<id>` | Describe a scene — per-fixture channel breakdown |
| POST | `/api/scenes/<id>/activate` | Apply existing workspace scene live. Optional `fade_ms` crossfades (default: the scene's own fade-in) |
| POST | `/api/scenes/<id>/record` | Update a scene from the live output (its own fixtures, or `all`) |
| POST | `/api/channel_values` | Put `values` on the rig, optionally over `fade_ms` (the Console's Blind mode) |
| POST | `/api/scenes/save` | Save a scene (XML or snapshot) into the workspace. `scene_xml` must be one QLC+ `<Function Type="Scene">` element; anything else is a 400 |
| POST | `/api/scenes/snapshot` | Snapshot the current live state as a new scene |
| POST | `/api/scenes/<id>/duplicate` | Clone a scene under a new name |
| PATCH | `/api/scenes/<id>` | Rename a scene and/or move its folder Path |
| DELETE | `/api/scenes/<id>` | Delete a scene from the workspace |
| GET | `/api/groups` | List fixture groups; `?brightness=1` adds each group's level (0-255, brightest brightness channel, null if unreadable) from one read of the output |
| POST | `/api/groups` | Create a fixture group |
| PATCH | `/api/groups/<name>` | Rename / re-describe / replace fixture list |
| DELETE | `/api/groups/<name>` | Delete a fixture group |
| POST | `/api/groups/<name>/fixtures` | Append fixtures to a group |
| DELETE | `/api/groups/<name>/fixtures` | Remove fixtures from a group |
| POST | `/api/groups/<name>/template` | Apply template to a group |
| GET | `/api/stage_layout` | Get stored room dimensions + fixture positions (each with an optional `rotation` in degrees, 0 = toward the front), plus `background`, the floor plan's version or null. Positions are returned as-is, no workspace cross-check. `labels` maps fixture ids to optional stage names ("L1"), `stage_edge` (metres from the back wall) and `locked` (true) appear only when set |
| POST | `/api/stage_layout` | Save room dimensions + fixture positions, and `labels` (stage names), `stage_edge` (null clears it) and `locked` (false clears it); each of those three left out = keep the stored one. While the stored plan is locked, a save that moves, turns or removes a placed fixture or moves the edge gets 409 with `moved` and the stored `layout` (new fixtures, names and room size still save; `locked: false` unlocks in the same save). Every fixture list in the UI follows the plan left to right and shows the stage name before the QLC+ name |
| GET | `/api/stage/colors` | Live display colour (`rgb`, or null without colour channels) and peak `level` per fixture, for the Stage tab |
| GET | `/api/stage/background` | The floor-plan image drawn under the Stage grid (404 when none) |
| POST | `/api/stage/background` | Upload a floor plan (multipart field `image`; PNG, JPEG or WebP, 8 MB max), replacing any old one |
| DELETE | `/api/stage/background` | Remove the floor plan |
| GET | `/api/midi/devices` | Connected MIDI input ports (probes rtmidi; `available` is false without python-rtmidi) |
| GET | `/api/midi/monitor` | MIDI tab poll: open ports (`system` marks Midi Through and QLC+'s own port), messages after `?after=<seq>`, latest value per control |
| GET/POST | `/api/midi/mappings` | List or add MIDI bindings (CC → `channel`/`master`; note → `scene`/`chase_toggle`/`blackout`); stored in `~/.qlcplus/midi_mappings.json` |
| PATCH/DELETE | `/api/midi/mappings/<id>` | Change or remove a MIDI binding |
| GET | `/api/midi/state` | Last raw MIDI value per binding |
| GET | `/api/osc` | OSC listener state, local addresses, feedback destination and the last 25 inbound messages |
| GET | `/api/osc/addresses` | OSC address (`/scene/<id>`, `/scene/<slug>`) of every scene and chase |
| POST | `/api/osc/settings` | Where OSC feedback goes: `sender` (reply to the last sender), `fixed` host:port, or `off`; saved to `~/.qlcplus/osc.json` |
| POST | `/api/osc/test` | Send `/state/test 1` to the feedback destination |
| GET | `/api/connections` | The Connections tab: MIDI, OSC and what extensions add, each with its state and last ten messages each way, plus triggers (when each last fired) and actions ([EXTENSIONS.md](EXTENSIONS.md#connections-triggers-and-actions)) |
| POST | `/api/connections/<id>/pair` | Run an extension connection's pairing; 404 when it has none, 409 while one is running |
| GET | `/api/fixtures` | List fixtures with `channel_info` and `stage_label`; `?order=stage` lists them left to right on the Stage plan |
| POST | `/api/fixtures` | Add fixtures from a definition QLC+ has: `{"manufacturer", "model", "mode", "universe" (from 0), "address" (1 to 512), "count", "name"}`, one after another from the address, then reload QLC+. 409 when one would overlap a patched fixture or pass channel 512, or with no workspace (`fixture_patch.py`) |
| GET | `/api/fixture_channels/<id>` | Per-fixture channel breakdown |
| PATCH | `/api/fixtures/<id>` | Rename a fixture or move it: any of `{"name", "universe", "address"}`, then reload QLC+. 409 on an overlap or past 512. The mode stays (remove and add to change it) |
| DELETE | `/api/fixtures/<id>` | Remove a fixture with its levels in scenes, its place in EFX, fixture and channel groups and Virtual Console sliders, its core groups and its Stage position and label, then reload QLC+. Answers what went in `removed` |
| POST | `/api/fixtures/<id>/identify` | Pulse a fixture so the operator can locate it |
| POST | `/api/fixture_definitions/reload` | Rebuild `.qxf` cache |
| GET, POST | `/api/fixture_profiles` | List your own definitions (and the values a profile can use); create one from `{"profile": {...}}` (shape in `qxf.py`) |
| GET, PUT, DELETE | `/api/fixture_profiles/files/<id>` | Read (`?download=1` for the file), save or delete one; deleting a patched profile with no library fallback needs `?force=1` |
| GET | `/api/fixture_profiles/library?q=` | Search the definitions QLC+ ships |
| GET | `/api/fixture_profiles/gobos[/<name>]` | The gobo images QLC+ ships, by the name a capability's `Res1` uses; one image for the editor's preview |
| POST | `/api/fixture_profiles/duplicate` | Copy a definition into your folder, optionally renamed |
| POST | `/api/fixture_profiles/import` | Add an uploaded `.qxf` (`?replace=1` to overwrite) |
| POST | `/api/fixture_profiles/restore` | Swap a profile's previous version (`.qxf.bak`) back in, deleted ones too: `{"id"}`. The file it replaces becomes the `.bak` |
| GET | `/api/fixture_profiles/ofl?q=` | Search the Open Fixture Library (goes out to the internet; 502/504 when it can't) |
| POST | `/api/fixture_profiles/ofl/import` | Download a fixture's QLC+ export from the Open Fixture Library and add it like an upload: `{"key": "chauvet-dj/slimpar-pro-w", "replace"?: true}` |
| POST | `/api/fixture_profiles/apply` | Restart QLC+ so it reads the definitions |
| POST, DELETE | `/api/fixture_test` | Drive one channel `{"fixture_id", "channel", "value"}`; release it |
| POST | `/api/channel` | Set a single fixture channel value (`channel` is 0-based; past the fixture's last channel answers 400) |
| GET | `/api/channel_values` | Live DMX channel values from QLC+ |
| POST | `/api/blackout` | Instantly zero every channel on targeted fixtures. With no groups it also stops the chases the server started in QLC+; 502 when the blackout didn't reach QLC+ |
| POST | `/api/batch` | Execute an ordered list of actions in one request |
| POST | `/api/diagnostics/test_dmx` | Run R→G→B→restore sweep across fixtures |
| GET | `/api/diagnostics/logs/<service>` | Tail systemd journal for an allowlisted service |
| POST | `/api/diagnostics/support_bundle` | A zip for a bug report, secrets struck out: `{"snapshot"?: true, "chat"?: true}`. 429 while another is being made |
| GET | `/api/diagnostics/system` | Pi-level health JSON (temp, load, memory, disk, uptime, USB) |
| GET | `/api/chases` | List chases in the workspace; each has `running` (started by the server and not stopped since; a QLC+ chase that ends by itself stays true until stopped) |
| GET | `/api/chases/<id>` | Describe a chase (full step list, scene names, timing) |
| POST | `/api/chases` | Create a new chase from name + ordered step list |
| DELETE | `/api/chases/<id>` | Remove a chase from the workspace (a running one is stopped first) |
| POST | `/api/chases/<id>/start` | Start chase playback (QLC+API setFunctionStatus 1). Once QLC+ reports the chase running, the channels it uses that the server had written are reset in QLC+'s Simple Desk so the chase shows on them (`released_channels`; see QLC_WEBSOCKET_API.md, "Simple Desk overrides") |
| POST | `/api/chases/<id>/stop` | Stop chase playback (QLC+API setFunctionStatus 0). The chase's fixtures stay dark until the next cue or look: the look that was up before the chase is not written back |
| GET | `/api/cue_lists` | List saved cue lists + runtime status. `?colors=1` adds each list's swatch colours; `?summary=1` leaves out each list's `cues` (`cue_count` stays), for pickers that only show the lists |
| GET | `/api/cue_lists/active` | Currently-playing cue lists, with elapsed time |
| GET | `/api/cue_lists/<id>` | Describe a cue list (full cue array, timing, runtime, song, rehearsal marks) with a `version` that changes whenever the stored list does. `?known_version=<version>` leaves out `cues` (and sets `cues_unchanged`) while it still matches: Show mode polls a running list that way twice a second and gets the cues only after an edit |
| POST | `/api/cue_lists` | Create a new cue list |
| PATCH | `/api/cue_lists/<id>` | Rename / re-describe / replace cues array |
| DELETE | `/api/cue_lists/<id>` | Remove (stops playback first if running) |
| POST | `/api/cue_lists/<id>/go` | GO — start cue-list playback from the top, or from `at_ms` / `at` (#142) |
| POST | `/api/cue_lists/<id>/pause` | Pause: the look and the elapsed time hold |
| POST | `/api/cue_lists/<id>/resume` | Resume from the paused time, re-applying the current cue's look |
| POST | `/api/cue_lists/<id>/seek` | Jump a running list to `at_ms` / `at`, keeping play or pause |
| POST | `/api/cue_lists/<id>/time` | Follow another app's playhead: `{"seconds": 83.5}`, like OSC `/cue_list/<id>/time`. Answers `state`: started, following, jumped, or held (by a blackout) |
| POST | `/api/cue_lists/<id>/stop` | Halt running cue list |
| GET/PUT | `/api/ai/models` | Which model Chat and Ask AI on a cue use, per provider: `{provider: {"chat": id, "cue_edit": id}}`, `""` = from `.env` (`OPENAI_EDIT_MODEL` / `ANTHROPIC_EDIT_MODEL`, then the provider's model). Saved to `~/.qlcplus/ai_models.json`. PUT refuses the OpenAI models that refuse `reasoning_effort: "none"` (GPT-6.2 Sol, GPT-6.2 Astra, GPT-6 Astra, GPT-6.1 Sol): they can't call tools on Chat Completions, and Chat and Ask AI answer with the same message if `.env` names one |
| POST | `/api/cue_lists/<id>/cues/<index>/suggest_edit` | Ask AI to change one cue (`index` from 0 in time order): `prompt`, optional unsaved `cues`, `song` context, `source` (`any` / `existing` / `new` / `tweak`) and `model` (overrides the setting; for `scripts/eval_cue_edit.py`). One provider call with `propose_cue` and a few tools that never reach the rig (`generate_scene` apply=false, `create_palettes`, `create_effect` start=false, `describe_scene`), at most `cue_edit.MAX_ROUNDS` rounds. Returns the validated cue, a field-by-field diff and anything it created; stores nothing. `source` `tweak` keeps the cue and asks for new levels for the palette or scene it uses instead (`look_tweak.py`, one `propose_levels` tool): returns `look`, `before_values`, `values` and per-fixture `level_changes`; the UI loads them into the level editor unsaved. Anthropic/OpenAI only |
| POST | `/api/cue_lists/<id>/preview` | Apply the cue active at `at_ms` without starting playback; optional `cues` previews unsaved edits |
| POST | `/api/preview/frames` | Read-only: simulate `cues` (or a `cue_list`, or a cue stack's GOs with `stack`/`cue_stack` and `gos`) on a virtual rig, from dark or (`initial: "live"`) from the rig's current levels, read via `getChannelsValues`, and return each fixture's colour, level and strobe rate over time, for the virtual rig drawer, with the Stage tab's `stage_edge` (or null). Never writes to QLC+. See [VIRTUAL_RIG_PREVIEW.md](VIRTUAL_RIG_PREVIEW.md) |
| GET | `/api/cue_lists/<id>/audio` | The cue list's song: the one uploaded with PUT, else a file placed by hand in `~/.qlcplus/audio/`. Byte ranges; 404 when only the waveform is stored. For the virtual rig drawer to play along in the browser; the Pi never plays it |
| PUT | `/api/cue_lists/<id>/audio` | Store the song (the file as the body, streamed to disk) once, by content, as `~/.qlcplus/audio/song_<sha256>.<ext>`; the same song is shared, never copied or written over. Up to `CUE_AUDIO_MAX_MB` (100), past the usual 1 MB limit; format sniffed from content; refused when the SD card would drop under 256 MB free |
| DELETE | `/api/cue_lists/<id>/audio` | Let go of the stored song; the file goes only when no timeline uses it and no snapshot recorded it (`song_library.py`). The waveform and audio name stay |
| POST | `/api/cue_lists/<id>/audio/library` | Use a stored song (`song`: file name or SHA-256, optional `name`, `decode`): the file is shared; the waveform is copied from a timeline using it, decoded on the Pi with `decode`, else `needs_waveform` asks the browser for one |
| GET | `/api/songs` | The song library: every stored song with title, length, size, timelines using it, snapshots that recorded it, `state` (`in_use` / `kept` / `unused`), plus disk use and the music folder |
| GET/DELETE | `/api/songs/<file>/audio`, `/api/songs/<file>` | Stream a stored song / delete it: refused while a timeline uses it, and while a snapshot recorded it unless `{"snapshots": true}` |
| POST | `/api/songs/prune` | Delete every unused song (`{"kept": true}`: kept ones too) |
| GET/PUT | `/api/songs/music_folder` | Browse the read-only music folder (`?path=` inside it; folders and audio only, no way out) / set it (`{"path"}`, under the attach roots; device admin) |
| POST | `/api/songs/music_folder/import` | Copy a song in from the music folder (`path`, optional `cue_list`, `name`); it stays in the library until deleted |
| GET | `/static/vendor/<path>` | Vendored JS/CSS (three.js), gzipped once and cached in memory, with an ETag; other files as plain static |
| GET | `/api/cue_lists/<id>/waveform` | Waveform peaks for the timeline (stored browser-decoded peaks, else a WAV in `~/.qlcplus/audio`) |
| PUT | `/api/cue_lists/<id>/waveform` | Store peaks the browser decoded from the show's audio, and the file name |
| DELETE | `/api/cue_lists/<id>/waveform` | Detach the audio (drops the stored peaks) |
| GET | `/api/cue_lists/<id>/marks` | Rehearsal notes on the list: markers at a time with an optional note, `resolved` flag, in time order, plus open/done counts. Also returned as `marks` by `GET /api/cue_lists/<id>` (Show mode reads them there) |
| POST | `/api/cue_lists/<id>/marks` | Drop a note: `at_ms` and optional `note` (one line, 280 chars). Without `at_ms` it lands at the running list's playback position; 400 when the list isn't running |
| PATCH/DELETE | `/api/cue_lists/<id>/marks/<mark_id>` | Change a note's text, `resolved` or `at_ms` / delete it |
| DELETE | `/api/cue_lists/<id>/marks/resolved` | Delete every resolved note on the list. Notes live in `~/.qlcplus/rehearsal_marks.json` (`rehearsal_marks.py`), apart from the cues: they never change a cue, saving the cues never drops them, deleting the list does |
| GET | `/api/cue_stacks` | Cue stacks (#140) and the active stack's state |
| GET | `/api/cue_stacks/active` | Active stack: current and next cue, running fade, follow, blackout flag |
| GET | `/show` | Show mode (#141): locked full-screen page for running a cue stack (`templates/show.html`). Served like `/`: gzipped copy kept per version, with an ETag |
| POST | `/api/cue_stacks` | Create a cue stack (`name`, `description`, `cues`) |
| GET/PATCH/DELETE | `/api/cue_stacks/<id>` | Describe / rename or replace cues / delete a cue stack |
| POST | `/api/cue_stacks/<id>/record` | Add (or replace by number) a cue holding the current output |
| POST | `/api/cue_stacks/<id>/go` | GO to the next cue, or `{"cue": n}` to jump; fades run on the QLC+ loop |
| POST | `/api/cue_stacks/<id>/back` | Fade back to the previous cue |
| POST | `/api/cue_stacks/<id>/release` | Stop fades and follows, clear the position |
| GET/POST | `/api/effects` | Effects (#146): saved effects and what's running / save one |
| PATCH/DELETE | `/api/effects/<ref>` | Change / delete an effect |
| POST | `/api/effects/<ref>/start`, `/stop`, `/api/effects/stop`, `/api/effects/tap` | Start / stop one / stop all / tap tempo |
| GET/POST | `/api/effects/tempo` | The tap tempo and the time of its last beat / set it (`bpm`, optional `phase`) |
| GET/POST | `/api/tempo` | What sets the shared tempo: the order, every source, which one drives and its last beat / set `order` (null for each effect's own tempo), `midi_port`, `fixed_bpm` |
| GET/POST | `/api/palettes` | Palettes (#145): list with the cues using each / create (captures the live output unless `values` given) |
| GET/PATCH/DELETE | `/api/palettes/<ref>` | Describe / rename or replace values / delete (`?force=1` when in use) |
| POST | `/api/palettes/<ref>/record`, `/apply` | Re-capture from the live output / put on the rig |
| GET | `/api/preshow` | Pre-show check (#143): verdict, problems, every check, fixtures with walk results |
| POST | `/api/preshow/walk` | Record a fixture walk result (`fixture_id`, `result`), or `{"reset": true}` |
| POST | `/api/diagnostics/dmx_readback` | Write test levels to an unused channel, read QLC+'s output back, restore it (`probes.py`) |
| GET | `/api/diagnostics/response_times` | QLC+ round trips and server pauses over 10 min; `?probe=N` (≤10) times N round trips first |
| GET | `/api/diagnostics/system_checks` | SD card (kernel log, read-only root, a 4 KB save test), clock (`timedatectl`) and snapshot freshness (`system_checks.py`) |
| GET | `/api/diagnostics/version` | What `deploy.sh` deployed (`.deployed.json`); `?latest=vX.Y.Z` compares it with a release |
| GET | `/api/diagnostics/integrity` | Broken references and unreadable files across the show's stores (`integrity.py`, read-only) |
| GET | `/api/diagnostics/summary` | The cheap pre-show checks as compact data for anything that polls (`diag_summary.py`): `v`, `seq` (status changes since start), `status`, `boot_id`, `uptime_s`, `clock_synced`, `app_version`, `checked_at` per tier, `signals` as `[status, value, since]`, and `show`. Answers from the background gatherer's last pass (fast checks every minute, disk, Wi-Fi, SD card and clock every 5, show data every 15); no DMX read-back, no QLC+ request. `?detail=1` adds each signal's sentence and the last pass's cost. 503 until the first pass |
| GET/POST | `/api/snapshots` | List / save show snapshots (`name`, `note`) |
| POST | `/api/snapshots/upload` | Add a snapshot file (multipart `file`, up to 40 MB) |
| GET/DELETE | `/api/snapshots/<file>` | Download / delete a snapshot (deleting also deletes the songs only it kept) |
| GET | `/api/snapshots/<file>/export` | The snapshot with the songs it recorded, streamed: `snapshot.zip`, `bundle.json`, `songs/<sha256>.<ext>` |
| POST | `/api/snapshots/import` | Add an export (the zip as the body, streamed, up to `SHOW_IMPORT_MAX_MB`, 2048): the snapshot joins the list, its songs the library, each checked against its hash |
| POST | `/api/snapshots/<file>/restore` | Replace the whole show (`{"confirm": true}`); saves the current show first. Keeps this device's `InputOutputMap` unless `"keep_output_patch": false`, and installs the snapshot's `fixtures/*.qxf` into `~/.qlcplus/fixtures` (a replaced file is kept as `.qxf.bak`) |
| GET | `/api/show/running` | Is a show running: a cue stack on a cue, or a cue list playing or paused (`running`, `cue_stack`, `cue_lists`) |
| GET/POST | `/api/show/resume` | After a restart: what was interrupted / resume it (`{"dismiss": true}` forgets it). The GET also carries `show_settings`, so an open Show mode page follows a settings change |
| GET/POST | `/api/show/settings` | Show mode's options, set on the Settings tab: `{"waveform": true}` draws the song's waveform while ♪ Music is ticked. Stored in `show_settings.json`, held in memory |
| GET | `/api/extensions` | Installed extensions, their UI panels and feature flags (empty with none installed). See [EXTENSIONS.md](EXTENSIONS.md) |
| GET/PUT | `/api/extensions/<name>/settings` | An extension's declared settings and values / save some (`~/.qlcplus/extensions/<name>.settings.json`) |
| any | `/api/ext/<name>/...` | Routes an installed extension adds |
| GET/PUT | `/api/ai/providers` | The AI providers and the order they are tried in (saving needs an extension provider) |
| POST | `/api/ai/scene` | Scene XML for a rig described in the request; what `lightsctl.sh` asks |
| POST | `/api/chat` | Agentic chat — server-side tool-use loop over Anthropic/OpenAI with access to 62 tools |

### Route capabilities

`route_capabilities.py` (pure) gives every core route and method one
capability: what the request does to the show. Nothing is refused because of
it. It is the classification any later check of who may do what reads.

| Capability | What it covers | Examples |
|---|---|---|
| `view` | Reading the show, the rig and its health | `GET` unless listed below, `/api/events`, `/api/preview/frames` |
| `show.run` | Running a show that exists | Cue stack and cue list transport, `/api/blackout`, `POST /api/grand_master`, `/api/show/resume`, `/api/output/reconnect` |
| `show.check` | Checking the rig before a show | `/api/preshow`, fixture walk, identify, DMX read-back, RF scan, writing rehearsal notes |
| `look.recall` | Putting a saved or named look on the rig | Scene activate, palette apply, effects and chases start and stop, flash, tempo, audio react, most of `/api/action` |
| `show.edit` | Changing what is stored, or raw levels | Writes on scenes, palettes, effects, cues, groups, stage plan and MIDI mappings; snapshots; `/api/channel`, `POST /api/channel_values`; workspace and snapshot downloads |
| `ai.build` | Asking an AI, and the chat history | `/api/chat`, `/api/command`, `suggest_edit`, `/api/conversations` |
| `device.admin` | The machine, its workspace, settings and logs | Workspace load, import and delete; fixture profiles; output patch; OSC, AI and Chat tool settings; connections; logs and the support bundle |

- `required(endpoint, method, body)` returns every capability a request
  needs. That is the route's own tag, except for `/api/action` and
  `/api/batch`, which need what each action they carry needs: a batch with a
  colour and a blackout needs `look.recall` and `show.run`.
- Anything unlisted is `device.admin`, an unknown action too.
- Extension routes (`/api/ext/...`) and pages are unlisted, so `device.admin`
  for every method. The core can't know what they do, and a `GET` may return
  an account or a key. They will need a way to declare their own before any
  check uses these tags.
- `SOCKET_EVENTS` does the same for Socket.IO messages, which reach the
  lights without a route.
- **Adding a route?** Add its method and endpoint to `ROUTES`.
  `tests/test_route_capabilities.py` fails on a route with no tag, and on a
  tag with no route.

### `/api/chat` — agentic conversation

The web UI's Chat tab posts the full message history here, the server runs
an Anthropic `tool_use` or OpenAI function-calling loop (provider from the
[chain](#ai-providers)), and returns the updated history plus a trace of which
tools were dispatched. The client still sends the history, and the server
also persists each conversation to SQLite (`chat_store.py`, default
`~/.qlcplus/chat_history.db`, override with `CHAT_DB_PATH`). The Chat tab's
conversation list uses `/api/conversations` (list, create, search, get,
delete, fork). Long conversations are summarised every
`CHAT_SUMMARIZE_EVERY` messages.

Tools internally dispatch via Flask's test client back into our own
endpoints (`POST /api/blackout`, `POST /api/cue_lists/<id>/go`, etc.), so
the chat agent behaves exactly the same as the MCP server (which is also
a thin wrapper over the same endpoints). The tools are the MCP catalog
itself (#201): `mcp_tools.py` is generated from `mcp-server/server.py` and
its HTTP helpers go through `_call_self`. `_build_chat_tools()` filters it
by the Chat tools setting (`chat_tools.json`, presets Operator / Show
builder / Custom, see `chat_tools.py` and
[MCP_SERVER.md](MCP_SERVER.md#the-in-app-chat-agent-uses-this-catalog-201));
password mode always removes the six admin and raw DMX tools. Two older
names still run for conversations that used them:
`update_scene_from_rig` (MCP `update_scene` with `from_rig=True`) and
`save_palette` (MCP `create_palette`). When
`LIGHTS_PASSWORD` is set, the test-client calls carry
`Authorization: Bearer <LIGHTS_PASSWORD>`, the same header the MCP server
sends, since they have no session cookie.

Provider support:

- `anthropic` — native `tool_use` blocks, recommended
- `openai`    — native function-calling, supported
- `ollama`    — not supported (tool-calling support varies by model)

Body:
```json
{
  "messages": [
    { "role": "user", "content": "Set the key lights to 3200K." }
  ]
}
```

Response includes the full updated `messages` array (assistant text +
tool_use blocks + tool_result blocks), a flat `tool_calls` summary for
telemetry, and `stop_reason` (`end_turn` / `max_iters` / `error`).
Bounded `max_iters=10` per call to prevent runaway loops. `stopped` lists the
tool calls the flash limits stopped (next section).

### Flash limits on Chat's tools

More than three flashes in a second can trigger a seizure in people with
photosensitive epilepsy. What the Chat model does is held under that. What a
person does is not.

**Where a command came from.** `_call_self(..., origin=)` puts an origin in
the in-process request's WSGI environ, beside the key that marks it
in-process. An HTTP client can't set an environ key (its headers arrive as
`HTTP_*`), so nobody outside can claim an origin or shed one. Only
`_chat_tool_transport` passes `ai`, and every Chat tool goes through it,
whichever provider's loop runs it. Everything else is `local`, with no new
limits: the web UI, Show mode, MIDI, OSC, the MCP server, an extension's
`ctx.call_core`, a cue that a running show fires, and `/api/command`. An
origin nobody has listed in `flash_limits.LIMITS` gets the strictest ones.

**MCP clients are local.** An MCP client is a program someone connected to
this rig on their own network, and it may be an AI. The server sees a request
like any other, with nothing to tell the two apart and no chat to show an
Allow button in.

| What Chat asks for | What happens |
|---|---|
| A strobe, or a blinking identify, over 3 Hz | Stopped |
| A saved scene, palette or flash with a strobe channel over 3 Hz | Stopped |
| Any other level on a strobe or shutter channel (role from the `.qxf`) | Runs at no more than the 3 Hz level; the answer says so in `held`. Ranges the definition marks as open or closed are left alone |
| The same light going up a fourth time within a second, or lights doing so in turn | Stopped. Going down never is |
| A chase, effect, timeline or cue stack, created, edited or started; a faster effect speed or tempo; a batch | Played for 10 seconds in `preview_sim.py` first, and stopped if any fixture, or the rig as a whole, flashes over 3 times in a second |
| Audio react | A plain flash leaves a third of a second between hits. Vibrate is stopped, and so is a flash stored in a timeline or a stack cue, where nothing would hold it |
| The same thing started four times in a second | Stopped |
| Light coming back after 4 blackouts or grand master moves in a minute | Stopped |

A flash is a pair of opposite changes of at least 10% of full, as in WCAG
2.3.1.

**The rig as a whole** is counted too, since lights that each stay under the
limit can flash the room in turn: four lights pulsing at 2.9 Hz, one after the
other, make almost 12 flashes a second. The measure is the mean level of the
lights that flash, those that go up and down again at least once, with the same
10% and the same 3 a second. Still lights are left out because they would only
water it down. A light's level is its brightest colour through its dimmer. A
wave or a chase that hands over from light to light keeps the mean level, so
it passes at any ordinary speed. So does one light at a time among more than
ten, which changes the room by less than 10%. Levels that Chat writes itself
are counted in the same way over the last second.

A simulation starts with every light full on, so an effect that would
only show once someone brings the lights up is still caught. A timeline is
checked from where it starts, in its busiest ten seconds, and for each effect
and chase in it alone. Effects already running on the same fixtures are played
along with a new one.

**Going dark always wins.** A blackout runs at once, however many there were
before it. A batch that passes runs as it was written: the blackouts it opens
with run before the check, and a later one runs in its turn, so a fade out
before it keeps its time. When the rest of a batch is stopped, its blackouts
run at once. A batch that can only bring light down isn't simulated. Grand
master moves down are never stopped either. The limit on them works the other
way round: it keeps the light from coming back up. A blackout from anyone
during a check beats what was being checked.

**Past a limit** nothing runs, and the tool's answer tells the model why. The
page shows a card with what was asked, the reason and an **Allow this once**
button, which posts to `/api/chat/approvals/<id>`:

- The id is random and made after the model's last word. It is only in the
  `/api/chat` reply: no message, tool answer or stored history has it.
- It stands for the exact request that was stopped. The body of the approval
  is ignored.
- It works once, for two minutes, and is kept in memory only. If what it would
  start has been edited since, it is refused.
- The route refuses any in-process caller, so no Chat tool or extension can
  use it, and `LIGHTS_PASSWORD` applies to it as to any other route.
- The model is told on its next turn that the action was allowed and ran.

**Where the code is.** `flash_limits.py` (pure) has the limits and every
decision. `flash_guard.py` turns a request into what the simulator plays:
`PLANS` has one planner per route, and `HARMLESS` the routes that can't make
light flash. **Adding a Chat tool?** Its route must be in one of the two, or
`tests/integration/test_flash_limit_routes.py` fails. Levels a request writes
itself are checked in `set_channel_values`, `_look_fade` and
`fade_brightness_live`.

A request that starts something (an effect, a chase, a timeline, a cue stack
GO) is stopped before it begins or not at all. The levels it writes on the
way are counted but never refused, since a refusal there would leave it half
done. A GO's own look is checked against the last second before the stack
moves. Only a batch or a palette over several groups can be refused
part-way, and its answer says so.

**The cost.** Cues are resolved on the hub with pauses, as the preview does.
The simulation then runs in the thread pool on plain data, with no locks,
logging or patched clock, and rests for a millisecond every five samples so
the hub isn't kept waiting for the interpreter. One request gets 4 seconds and
12 simulations. More than that counts as not checked, so it is stopped. The
`flashlimit` scenario in `tests/_eventlet_stress.py` covers it. How long a
check takes on a Pi 3 has not been measured.

**Not covered:** programs built into a fixture (macro and effect channels),
flashes that add up from what a person runs on other channels, colours that
change in turn across the rig at the same brightness, fixtures whose own
strobes run out of step, and a tapped or heard tempo that rises after an
effect that follows it was started, while each effect keeps its own tempo.

**A shared tempo** (`tempo_sources.py`, the order on the Audio tab) is
covered, since a MIDI clock can go from 120 to 280 BPM with nobody touching
the lights. When Chat starts an effect that follows a tempo,
`flash_limits.cycles_limit` works out how many cycles a second it may ever
run. When the shared tempo asks for more, the effect goes to half time (or a
quarter, and so on), so it stays on the beat, and comes back when the tempo
does. The runner also never moves such an effect faster than its limit while
it catches up with a beat. Effects that share a fixture share the limit. A
timeline or stack Chat set going counts as Chat's. What a person starts has
no limit, here as elsewhere. `GET /api/effects` has `slowed` on a running
effect that is held back. If the limit can't be worked out, a low one is
used.

### `/api/action` vs `/api/command`

Both routes ultimately call `execute_lighting_action`. The difference is the
front end:

- `/api/command` accepts free-form text, runs it through the AI interpreter
  (OpenAI / Anthropic / Ollama), and dispatches the resulting action. Used by
  the web UI's chat input.
- `/api/action` accepts a structured `{action, parameters, groups}` payload
  and dispatches directly. Used by the **MCP server** at `:5001/mcp`, where an
  LLM agent is already on the other end of the connection — calling
  `/api/command` would double-LLM.

Both take an optional `fixtures` list of fixture IDs alongside `groups`; the
targets are the union of the two. The Stage tab's "Light these" uses it.
Live actions (colour, brightness, Kelvin, strobe, fade) simply touch those
fixtures. Generated scenes and templates can't be built per fixture, so with
`fixtures` set they are generated for the whole rig and every other
fixture's values are dropped before the scene is applied
(`_filter_scene_xml_fixtures`).

Schema for `POST /api/action`:

```json
{
  "action": "adjust_color",
  "parameters": { "color": "warm", "intensity": "75%" },
  "groups": ["key-lights"]
}
```

Valid actions match `execute_lighting_action`'s dispatcher: `apply_template`,
`generate_scene`, `adjust_brightness`, `adjust_color`, `color_temperature`,
`palette`, `strobe`, `fade`, `activate_scene`.

> **Note**: `palette` ignores the top-level `groups` argument — its
> assignments dict's keys *are* the targets.

## Failure Modes & Recovery

- **QLC+ wedged after a previous bad version leaked sockets**: restart QLC+
  with `./lightsctl.sh restart`. The control server will reconnect on the
  next request.
- **QLC+ stops accepting new connections** (seen on the Pi after days of
  normal use, and within ~15 minutes when something connects every 30 s, so
  it seems to break after a few dozen connections; DMX and the open
  WebSocket keep working, so nothing looks wrong until a reconnect fails):
  a watchdog (`qlc_watchdog.py`) checks the control server's own link every
  30 s and opens nothing while it's up (#187). When the link is down it tries
  to reconnect; after three failures with the service running it restarts
  `qlcplus-web` (at most once every ten minutes) and the last look is put
  back. `QLC_WATCHDOG=0` /
  `QLC_AUTO_RESTART=0` turn it off.
- **The control server restarts mid-show**: where the show was is saved to
  `show_state.json` (`show_state.py`) and read back at startup. The cue
  stack position comes back by itself; effects and cue lists wait for
  `POST /api/show/resume`. A show in Blackout stays dark after a reboot
  (the boot look restore is skipped). The look itself is restored as before
  (`last_look.*.json`), now saved without running effects mixed in.
- **Control server can't open the initial WebSocket**: it prints
  `✗ QLC+ WebSocket connect failed: ...` and continues. The next API call
  triggers a lazy retry.
- **Connection drops mid-session**: the reader task exits, explicitly closes
  the socket, and clears `_qlc_ws`. The next request reopens.
- **AI prompt times out**: OpenAI/Anthropic latency dominates total request
  time (1-20s typical). `execute_ms` in the `/api/command` response shows
  pure DMX time; subtract from `total_ms` for AI inference time.
