# Extensions

**Status:** accepted, with a working prototype (`control-server/extensions.py`,
`examples/hello-extension/`). Written 2026-12-07.

## Context

Some features belong in separately installed packages rather than in this
repo: features with their own release cycle, their own dependencies, or their
own distribution terms. The server needs a way for such a package to plug in
without the core importing it, knowing its name, or changing behaviour when
it is absent.

Constraints from the code as it is:

- `app.py` is one Flask app whose routes are declared at import time, run
  under gunicorn with one eventlet worker (see
  [CONTROL_SERVER_ARCHITECTURE.md](CONTROL_SERVER_ARCHITECTURE.md#run-model-gunicorn--eventlet-issue-47)).
- The Flask process is the single writer to QLC+. Nothing else may open the
  QLC+ WebSocket or run code on the QLC+ loop thread.
- The UI is one template, `templates/index.html`, with no build step. Tabs
  are hard-coded buttons plus `<div id="<tab>-tab" class="tab-content">`
  panels, routed through `switchTab()`.
- The MCP server is a separate process (`mcp-server/server.py`) that calls
  the control server over HTTP.
- A host layer (`control-server/host.py`) holds the machine-specific
  operations; see
  [CONTROL_SERVER_ARCHITECTURE.md](CONTROL_SERVER_ARCHITECTURE.md#host-layer).

## Decision

An extension is an installed Python package that declares an entry point.
At import time `app.py` finds every entry point in the `lightspi.extensions`
group, calls each one's `register(ctx)`, and mounts what it declared. The MCP
server does the same with the `lightspi.mcp` group. The core ships no
extension and works the same with none installed.

```toml
# the extension's pyproject.toml
[project.entry-points."lightspi.extensions"]
hello = "lightspi_hello:register"

[project.entry-points."lightspi.mcp"]
hello = "lightspi_hello.mcp:register"
```

```python
# lightspi_hello/__init__.py
from flask import Blueprint, jsonify

LIGHTS_API = 1

def register(ctx):
    bp = Blueprint("hello", __name__)

    @bp.get("/ping")                       # → GET /api/ext/hello/ping
    def ping():
        return jsonify(greeting=ctx.settings()["greeting"])

    ctx.add_blueprint(bp)
    ctx.add_panel("hello", "Hello", "panel.js")   # → a "Hello" tab
    ctx.add_setting("greeting", label="Greeting", default="Hello")
    ctx.add_flag("ready", True)                   # → flags["hello.ready"]
```

The full, runnable version is in
[`examples/hello-extension/`](../examples/hello-extension/).

## Discovery

- **Entry points** through `importlib.metadata.entry_points(group=...)`. Any
  installer that writes package metadata works (pip, uv, a wheel copied
  into the venv). The entry point's name is the extension's name: lower
  case, `a-z0-9_-`, at most 32 characters. It becomes the URL segment, the
  tab id and the settings file name. Two packages claiming the same name:
  the first by sort order loads, the second is reported as failed.
- The entry point resolves to a `register(ctx)` function or to a module that
  has one.
- **Contract version.** The module (or the function) may set
  `LIGHTS_API = 1`. The core provides `extensions.API_VERSION`. An extension
  that asks for a different major version is refused with a clear message
  rather than half-loaded. Additions that keep old extensions working do not
  bump it.
- **When.** Once, at the end of `app.py`'s import, after every core route is
  declared and before the first request (Flask refuses new blueprints after
  that). Under gunicorn the worker imports `app.py` after eventlet's
  monkey-patch, so extensions see the patched world, the same as the core.
- **Switches.** `LIGHTS_EXTENSIONS=off` loads nothing (safe mode).
  `LIGHTS_EXTENSIONS_DISABLED=a,b` skips the named ones. Both are read from
  the environment, so they go in `.env` on the Pi.
- **Desktop builds.** A frozen (PyInstaller) build must bundle the
  extension's `*.dist-info` (`--copy-metadata <package>`), or
  `importlib.metadata` will not see it.

## The contract: `ExtensionContext`

`register(ctx)` only *declares*. The context collects the declarations and
the loader applies them after `register` returns; if `register` raises,
nothing it declared is mounted.

| Call | What it does |
|---|---|
| `ctx.add_blueprint(bp)` | Mounts a Flask blueprint under `/api/ext/<name>`. All of an extension's blueprints are nested in one parent blueprint, and names are checked before anything is registered, so a clash fails the whole extension before any of its routes exist. |
| `ctx.add_panel(id, title, script, hint=, placement=)` | Adds a piece of UI: a tab (the default), a card in Settings (`"settings"`) or a header badge (`"header"`). `script` is an ES module served by the extension itself, under `/api/ext/<name>/` (a relative path is resolved there; anything else is refused). |
| `ctx.add_page(id, title, view, hint=)` | Serves a page of its own at `/ext/<name>/<id>`: `view` is a Flask view function answering GET, usually with a whole HTML document. See [pages](#pages). |
| `ctx.add_cue_field(id, label, type=, options=, short=, help=, visible=)` | A field in the cue editor, stored in the cue. See [cue data](#cue-data-and-cue-fields). |
| `ctx.add_setting(key, label=, type=, default=, help=)` | Declares a setting (`string`, `bool`, `number` or `secret`). The core stores it and edits it in Settings → Extensions. |
| `ctx.add_flag(name, value_or_callable)` | A feature flag the UI reads as `flags["<ext>.<name>"]`. A callable is evaluated on each manifest request; if it raises, the flag reads false. |
| `ctx.add_accent(provider)` | The install's accent colour, decided while the server runs. See [accent colour](#accent-colour). |
| `ctx.add_service(name, target, native=False)` | A background loop, started after the core runtime is up. See [threads](#threads-eventlet-and-the-qlc-loop). |
| `ctx.on_event(types, callback)` | Calls `callback(event_type, data)` for each of the server's events of those types. Returns a function that ends the subscription. See [events](#events). |
| `ctx.on_restore(fn)` | Calls `fn(members, manifest)` during every snapshot restore, before QLC+ restarts. See [show data](#show-data-paths-snapshots-and-restore). |
| `ctx.add_preshow_check(fn, label=)` | A line in the pre-show check, a warning at most. See [pre-show checks](#pre-show-checks). |
| `ctx.add_connection(id, title, status=, settings=, pair=)` | A card on the Connections page, for an app or a device. Returns a handle that notes messages. See [connections](#connections-triggers-and-actions). |
| `ctx.add_trigger(id, label, params=, connection=)` | Something that can happen, with the values it carries. |
| `ctx.fire_trigger(id, **values)` | Says that a trigger happened. Safe from any thread. |
| `ctx.add_action(id, label, params=, run=, connection=)` | Something that can be done. |
| `ctx.add_clock_source(id, label, snapshot=)` | A tempo source for the order on the Audio tab. See [tempo sources](#tempo-sources). |
| `ctx.add_audio_effect(id, label, start=, frame=, parse=, hint=)` | An audio-reactive effect, run by the core's effect loop. See [audio effects](#audio-effects-and-readings). |
| `ctx.audio_snapshot()` | The mic's readings now: loudness, bands, tone, the last hit, the beat and the bar. See [audio effects](#audio-effects-and-readings). |
| `ctx.add_socket_handler(event, fn)` | Answers the Socket.IO event `ext.<name>.<event>`. See [Socket.IO](#socketio). |
| `ctx.add_ai_provider(name, label=, wire=, endpoint=, headers=, available=, ...)` | A place the core can send its AI requests. See [AI providers](#ai-providers). |
| `ctx.ai_messages(purpose, messages=, ...)` | One AI request through the core's provider chain. See [AI providers](#ai-providers). |
| `ctx.settings()` | Current setting values, defaults filled in. |
| `ctx.call_core(method, path, body)` | An in-process call to the core's own API (`_call_self`, the same path the chat agent uses), with GET, POST, PUT, PATCH or DELETE. Returns the response's JSON object plus `status_code`; check that rather than guessing from the body. The few routes that answer with a JSON list return the list. **The only way an extension changes the lights.** |
| `ctx.snapshot(name, note="", keep=False)` | The show as it is now, as snapshot bytes; saved in the user's list only with `keep=True`. See [show data](#show-data-paths-snapshots-and-restore). |
| `ctx.snapshot_bytes(file)` | A saved snapshot's bytes, by file name. |
| `ctx.paths` | Where the show's files live: `data_root`, `snapshot_dir`, `audio_dir`, `chat_db`, `user_fixtures_dir`. Read-only. |
| `ctx.clock_status()` | The clock check the pre-show check shows: `status`, `detail`, and `info` (what `timedatectl` said, or None). |
| `ctx.listen_midi_timecode(port, sink)` | Hear MIDI timecode on one MIDI input. See [MIDI timecode](#midi-timecode). |
| `ctx.call_on_hub(fn, ...)` | Hand work from a native thread to the eventlet hub. |
| `ctx.run_blocking(fn, ...)` | Run a blocking call in eventlet's thread pool and wait for it without freezing other greenlets. |
| `ctx.data_dir` | `~/.qlcplus/extensions/<name>/`, created on first use (`LIGHTS_DATA_DIR` moves `~/.qlcplus`; `LIGHTS_EXTENSIONS_DATA_DIR` moves just the parent). |
| `ctx.log` | The server's structlog logger, bound to `extension=<name>`. |

Extensions must not import `app` or use its private names. The context is the
whole API, and only the context is kept stable across releases.

## What an extension can add

### Routes

Blueprints are mounted at `/api/ext/<name>/...`. Living under `/api/` gives
them the core's behaviour for free:

- `_require_auth` gates them when `LIGHTS_PASSWORD` is set (401 JSON, or a
  bearer token for programmatic callers);
- the JSON 413 handler, CORS, the security headers and gzip apply.

An extension never shadows a core route, because the core owns everything
outside `/api/ext/` and `/ext/`.

### UI panels, through a manifest

`GET /api/extensions` returns the manifest the page reads at start-up:

```json
{
  "api_version": 1,
  "enabled": true,
  "extensions": [{"name": "hello", "version": "0.1.0", "status": "loaded",
                  "error": null, "panels": ["ext-hello-hello"],
                  "settings": [...], "services": [...]}],
  "panels": [{"id": "ext-hello-hello", "extension": "hello", "title": "Hello",
              "placement": "tab",
              "script": "/api/ext/hello/panel.js", "api": "/api/ext/hello"}],
  "pages": [],
  "cue_fields": [{"extension": "hello", "field": "name", "label": "Greet on GO",
                  "type": "choice", "short": "Hello",
                  "options": "/api/ext/hello/names", "help": ""}],
  "flags": {"hello.ready": true}
}
```

Where a panel goes is its `placement`:

| `placement` | What the page adds | When it is mounted |
|---|---|---|
| `tab` (default) | A tab button (and a More-sheet entry on phones), a `<div id="ext-<ext>-<panel>-tab" class="tab-content">`, and the id in `VALID_TABS`, so `?tab=` deep links work. | The first time the tab opens. |
| `settings` | A card titled `title` in the Settings tab, with its own jump link. | The first time Settings opens. |
| `header` | A small badge in the page header, with `hint` (else `title`) as its tooltip. Keep it to a few words or an icon: it is one line and gets clipped on narrow screens. Not shown on `/show`. | When the page loads. |

To mount, the page runs `import(script)` and calls the module's
`mount(element, api)`:

```js
export async function mount(el, api) {
  const data = await api.fetchJSON('/ping');   // GET /api/ext/hello/ping
  el.textContent = data.greeting;
}
```

`api` carries `extension`, `panel`, `api` (the URL prefix),
`fetchJSON(path, options)` (prefixed, JSON in and out, throws on HTTP
errors), `flag(name)` and `settings()`.

Panels use the template's own classes (`tool-panel`, `field-input`,
`btn-primary`, `result-bar`) and CSS tokens (`var(--ink)`,
`var(--amber-tungsten)`), so they follow the install's branding. They should
not restyle anything outside their own element.

`ctx.placements` lists the placements the server knows. It and the
`placement` argument are additions to contract version 1: an extension that
should also load on an older server checks
`getattr(ctx, "placements", ("tab",))` before passing `placement`.

### Pages

A panel lives inside the control page. Some things want a page to
themselves: a full-screen busking surface for a tablet, a kiosk view, a
display for a projector. `ctx.add_page` serves one:

```python
from flask import render_template_string

PAGE = """<!doctype html>
<html><head><meta name="viewport" content="width=device-width">
<title>Pads</title></head>
<body><button id="front">Front</button>
<script>
  const pad = document.getElementById('front');
  let hold = null;
  pad.onpointerdown = async () => {
    const r = await fetch('/api/flash', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({group: 'Front'})});
    hold = (await r.json()).hold;
  };
  pad.onpointerup = () => hold && fetch(`/api/flash/${hold}/release`, {method: 'POST'});
</script></body></html>"""

def register(ctx):
    ctx.add_page("pads", "Pads", lambda: render_template_string(PAGE))
```

- The page is at `/ext/<name>/<id>`, GET only. `id` follows the same rules
  as a panel id.
- It is outside `/api/`, so with `LIGHTS_PASSWORD` set a visitor who isn't
  signed in is sent to `/login` and back, as for the main page.
- Its scripts are same-origin, so they call the core's API and the
  extension's own routes under `/api/ext/<name>/` directly. For assets
  (scripts, styles, icons), serve them from a blueprint.
- The manifest lists each page under `pages` (`id`, `extension`, `title`,
  `path`, `hint`, `api`), and Settings → Extensions shows an **Open** link
  for each.
- Pages go in their own blueprint, `extpage_<name>`, mounted in the same
  step as the extension's API blueprints: if either clashes, neither is
  mounted.

`add_page` is an addition to contract version 1: an extension that should
also load on an older server checks `hasattr(ctx, "add_page")` first.

A page that holds momentary flashes should press and release them over a
Socket.IO connection (`flash_press` / `flash_release` events) rather than
HTTP: the server lets go of a connection's flashes when it drops, so a
tablet that loses Wi-Fi mid-press can't leave a group stuck on
([EFFECTS.md](EFFECTS.md#flash)). See [Socket.IO](#socketio) for timing a
round trip and adding events of your own.

### Cue data and cue fields

A cue in a cue stack can carry an extension's own data, so that "switch this
camera" or "start that video" lives on the cue: it is renumbered, duplicated,
copied and snapshotted with it, and restored with it.

**The data.** A cue's optional `ext` is an object keyed by extension name.
Each extension owns its key, and may put any JSON value there. The server
keeps the whole object as sent and never interprets it.

| Rule | |
|---|---|
| Keys | Extension names (`a-z0-9_-`, at most 32, starting with a letter). |
| Size | 4096 bytes of compact UTF-8 JSON for a cue's whole `ext`. |
| Depth | 6 objects and lists inside each other, counting `ext` itself. |
| Numbers | Finite. |

Anything else is a `400` naming the problem, and nothing is saved. A save that
replaces a stack's cues (`PATCH`) keeps the `ext` of a cue sent without one,
so agents and scripts that don't know about it can't drop it; `"ext": {}`
clears it. A cue sent without its id takes the data only of a cue with the
same number, label and look. Keep what you store small and stable: an id or a
name, not a copy of the thing it names.

**A field in the editor.** `ctx.add_cue_field` adds one to every cue's row:

```python
ctx.add_cue_field("name", "Greet on GO", type="choice", options="names", short="Hello")
```

| Argument | |
|---|---|
| `id`, `label` | The value is stored as `ext["<extension>"]["<id>"]`, a string. |
| `type` | `"text"` (default) or `"choice"`. |
| `options` | For a choice: a route of the extension answering `{"options": [...]}`, strings or `{"value", "label"}`. Read when a stack is opened and when the list is focused; answer quickly and from memory. A stored value that isn't listed is shown as such, not dropped. |
| `short` | At most 12 characters: the tag beside the value on each row. |
| `help` | A tooltip. |
| `visible` | A callable asked each time the page reads the manifest. False leaves the field out (stored values stay), for a feature that is switched off. |

The core draws the field with its own classes and puts the extension's text in
as text, never as HTML.

**Acting on it.** The [`cue_stack` event](#events) carries the fired cue,
`ext` included, as `data["current"]`. It is delivered on the extension's own
green thread after the GO, so a GO never waits for an extension:

```python
def on_stack(event_type, data):
    if data["active"] and data["fired"] != last["fired"]:
        last["fired"] = data["fired"]
        own = ((data["current"] or {}).get("ext") or {}).get(ctx.name) or {}
```

The same cue is in `GET /api/cue_stacks/active` and in the stack's cues, for an
extension that reads them through `ctx.call_core`. To write `ext` from code,
read the stack, change your own key and `PATCH` the cues with
`base_cues_version`.

`add_cue_field` is an addition to contract version 1: an extension that should
also load on an older server checks `hasattr(ctx, "add_cue_field")` first. An
older server drops `ext` when a stack is saved.

### Settings

Declared settings are stored by the core in
`~/.qlcplus/extensions/<name>.settings.json` (written atomically) and served
by `GET/PUT /api/extensions/<name>/settings`. Settings → Extensions renders
the form, which also lists every installed extension with its version and
status. Stored values that no longer fit the schema (an extension changed a
type) fall back to the default instead of failing.

A password or a token is a setting of type `"secret"`, never `"string"`,
which anyone who can open the page can read. `ctx.settings()` gives its value
(None until it is set). The browser never gets it: `GET` and `PUT` answer
None for it and list the set ones under `secrets_set`, and the form shows
"Set" and a Clear button. In a `PUT`, a secret that is left out keeps its
value and `""` clears it. It can't have a default. It is stored as text in the
extension's settings file, readable by the server's user only. An older server
refuses the type: check `"secret" in getattr(ctx, "setting_types", ())`
first, and keep the secret in `data_dir` there.

### Feature flags

Flags let the UI, and other clients, ask "is this capability on?" without
knowing anything about the extension. They are read-only from the outside
and computed by the extension. The core reports them and never changes its
own behaviour because of them.

### Accent colour

`ctx.add_accent(provider)` lets an extension set the one action colour
(`--amber-tungsten`) for the whole install: the main page, Show mode and the
sign-in page. `provider()` is called each time one of those pages is rendered
and returns `"#rrggbb"` (or `"#rgb"`), or None to leave `BRAND_ACCENT` in
charge, so a change shows on the next page load with no restart. The core
works out the text colour that goes on it.

- It runs on the request's greenlet: answer from memory, with no network
  and no disk.
- Anything that is not a hex colour counts as None. A provider that raises
  is skipped (and logged once), so it never takes a page down.
- With several extensions, the first loaded one that gives a colour wins.
- `GET /api/brand` reports the accent in use, the `BRAND_ACCENT` default and
  `accent_source` (`env` or `extension`), for a page that wants to show both.
- Servers older than this have no `add_accent`; check with
  `hasattr(ctx, "add_accent")`.

### Background services

`ctx.add_service(name, target)` runs `target()` on its own thread once
`init_runtime()` has started the QLC+ link, restored the show, and started
audio, MIDI and OSC. A service that returns is `stopped`; one that raises is
`failed`, with the error in the manifest. Nothing restarts it: a service
that should run forever loops and handles its own errors.

### Events

`ctx.on_event(types, callback)` tells an extension what the server does,
without polling. `types` is one event type or a list of them:

```python
def register(ctx):
    last = {"fired": 0}

    def on_stack(event_type, data):
        if data["active"] and data["fired"] != last["fired"]:
            last["fired"] = data["fired"]
            ctx.log.info("cue_fired", cue=data["current"]["number_text"])

    ctx.on_event("cue_stack", on_stack)
```

They are the events the browser gets from `GET /api/events`, with the same
`data`. Each `data` also has `timestamp` (epoch milliseconds).

| Type | Published when | `data` |
|---|---|---|
| `cue_stack` | GO, Back, a jump or release, and as the running cue changes (delay, fade, follow, blackout). | The state `GET /api/cue_stacks/active` answers with. |
| `cue_stack_modified` | A stack is created, saved, recorded into or deleted. | `id`, `action` |
| `scene_activated` | A scene is activated. | `scene_id`, `scene_name` |
| `channel_change` | Channel levels are written. | `channels`: a list of `{channel, value}` |
| `grand_master` | The grand master moves. | `value`, `percent` |
| `master_changed` | The master channel is set. | `value` |
| `effects` | Effects start or stop. | `running` (effect ids) |
| `effects_speed` | The effect speed multiplier changes. | `multiplier` |
| `effects_tempo` | The tap tempo changes: tapped, or set with `POST /api/effects/tempo`; or another source takes over the shared tempo. | `tap_bpm`, `audio_bpm`, `speed_multiplier`, and `shared` (`source`, `label`, `bpm`) when one tempo drives everything |
| `tempo_source` | Another source starts driving the shared tempo, or it's switched off ([tempo sources](#tempo-sources)). | `source` (null for none), `label`, `bpm`, `previous`, `reason`: `dropped`, `back`, `found`, `first` or `order` |
| `flash_state` | A flash is pressed or released, or a blackout ends them all. | `holds` (each one's `id`, `owner`, `key`, `channels`, `ltp_channels`), `owners` (how many different connections or callers hold them) |
| `chase_started`, `chase_stopped` | A chase starts or stops. | `chase_id`, `chase_name` |
| `group_modified` | Fixture groups change. | `group_name`, `action` |
| `show_resume` | The offer to resume an interrupted show changes. | What `GET /api/show/resume` answers with. |
| `show_changed` | A file a snapshot carries is written: the workspace (scenes, chases, fixtures), cue lists and stacks, groups, palettes, effects, MIDI and OSC settings, the stage plan and its image, custom fixture definitions. A restore sends one for everything. | `members`: snapshot member names (`workspace.qxw`, `palettes.json`, `stage_background`, `fixtures/`, ...) |
| `snapshot_saved` | A snapshot is saved, by the user, by a restore (the automatic "before" one), by `ctx.snapshot(keep=True)`, or uploaded. | `file`, `name`, `note`, `auto`, `uploaded` |
| `qlc_reconnect`, `qlc_disconnect` | The link to QLC+ comes up or drops. | `url` |
| `qlc_watchdog` | QLC+ is found wedged, or recovers. | `wedged` |
| `qlc_process` | Something happens to a QLC+ the server runs itself. | `event`, and the process's details |
| `midi_dispatch` | A MIDI message runs an action. | `port`, `mapping_id`, `action` |
| `midi_mapping_modified` | A MIDI mapping changes. | `mapping_id`, `action` |
| `chat_tools_changed` | The in-app Chat's tools change. | `preset`, `count` |
| `audio_bpm`, `audio_onset`, `audio_level` | The microphone hears a tempo, a beat or a level. `audio_level` is frequent. | `bpm`; `onset_ms`, `rms`, `kind`; `level`, `bands` |

`ctx.event_types` lists the types the server knows. Asking for another one is
an `ExtensionError`, so a typo fails loudly. The SSE stream's `audio_state`
and `service_status` are not among them: it makes those up for each browser.

**One `cue_stack` event is not one cue fired.** It is a snapshot of the stack,
sent more than once per cue. `data["fired"]` counts the cues fired since the
server started (GO, Back, a jump, a follow; not release, and not resuming a
paused timeline), so a new value with `active` true means a cue just fired,
even the one the stack was already on.

How delivery works:

- One call per event, in the order published. Each `on_event` call has its
  own queue and its own green thread, on the eventlet hub, never the QLC+ loop
  thread. Subscribe to several types in one call to keep their order.
- `data` is the callback's own copy.
- A callback that raises is logged (`extension_event_failed`, at most once a
  minute) and gets the next event as usual.
- A slow callback delays only its own later events. Its queue holds 500;
  beyond that, new events are dropped and logged (`extension_event_dropped`).
- The [thread rules](#threads-eventlet-and-the-qlc-loop) apply: a callback
  that blocks without yielding (CPU work, a C library) freezes the whole
  server. Use `ctx.run_blocking`.
- Delivery starts with the background services; events published during
  start-up wait in the queue. Subscribing later (from a route or a green
  service) works too, and gets events from then on.
- `register()` raising leaves no subscription. Unloading an extension ends
  all of its subscriptions (a call already running finishes). The server has
  no unload control yet, so today that means until it restarts.

`on_event` is an addition to contract version 1: an extension that should also
load on an older server checks `hasattr(ctx, "on_event")` first, and polls if
it is missing.

### Show data: paths, snapshots and restore

A backup or sync extension needs the show's files, to know when they change,
and to put its own files back when a snapshot is restored.

```python
def register(ctx):
    def backup(event_type, data):
        if event_type == "snapshot_saved":
            upload(ctx.snapshot_bytes(data["file"]))       # one the user saved
        else:                                              # show_changed
            upload(ctx.snapshot("Nightly backup"))         # not added to the user's list

    ctx.on_event(["snapshot_saved", "show_changed"], backup)

    def restore(members, manifest):
        # The core has written the snapshot's files; QLC+ hasn't restarted yet.
        restore_own_files(manifest["created"])

    ctx.on_restore(restore)
```

- **`ctx.snapshot(name, note="", keep=False)`** packs the show exactly as
  `POST /api/snapshots` does (same zip, same manifest) and returns the bytes.
  With `keep=False` nothing is written: the user's snapshot list doesn't
  change and no `snapshot_saved` is sent. `keep=True` saves it in the list as
  well. A name or note that is too long is an `ExtensionError`; no workspace
  yet is `FileNotFoundError`. Packing reads and zips the whole show off the
  hub (it can take a second on a Pi 3), so don't call it on every
  `show_changed`: debounce, and snapshot once the edits stop.
- **`ctx.snapshot_bytes(file)`** reads a saved snapshot by the file name the
  `snapshot_saved` event or `GET /api/snapshots` gives. Any other name is an
  `ExtensionError`.
- **`ctx.paths`** says where the files are, read each time (they can move):
  `data_root` (`~/.qlcplus` or `LIGHTS_DATA_DIR`), `snapshot_dir`,
  `audio_dir` (cue list audio, which snapshots don't carry), `chat_db` and
  `user_fixtures_dir`. Read them; change the show only through the API.
- **`show_changed`** comes once per write that changes a file (saving the
  same bytes again sends nothing), so a burst of edits is a burst of
  events. Debounce before doing anything slow.
- **`ctx.on_restore(fn)`** is called with `members` (member name → bytes,
  read-only, already validated) and the snapshot's `manifest`, after the
  core has written every file and before QLC+ restarts. Hooks run in load
  order on the hub, inside the restore request: keep them short, or use
  `ctx.run_blocking`. One that raises (anything, `SystemExit` and an
  `eventlet.Timeout` of its own included) is logged and listed as failed in
  the restore's answer (`"extensions": [{"extension", "ok", "error"}]`); the
  restore carries on, and QLC+ restarts whatever the hooks did.

### Pre-show checks

`ctx.add_preshow_check(fn, label=None)` adds a line to the pre-show check
(the Check tab and `GET /api/preshow`). `fn()` returns `(status, message)`
or `{"status": ..., "message": ...}`, with status `ok`, `warn`, `fail` or
`skip`:

```python
ctx.add_preshow_check(lambda: ("ok", "Backed up 10 min ago") if fresh()
                      else ("warn", "No backup today"), label="Backup")
```

- An extension's line is a **warning at most**: `fail` is shown as `warn`,
  so an extension can never make the check say the show isn't ready.
- It runs on the hub every time the check runs, beside the other
  extensions' checks. Answer from memory, or from something a service keeps
  up to date; don't use the network here. A check that hasn't answered
  within a second shows as a warning, "Didn't answer within 1 s".
- A function that raises, or returns something else, shows as a warning
  saying so. The line's id is `ext-<name>-<n>`.
- `ctx.clock_status()` gives the clock line's verdict, for an extension that
  must not trust the time before NTP has synchronised (a Pi has no clock
  battery).

### Connections, triggers and actions

The Connections tab lists every app and device the server talks to, with its
state and its last messages. An extension that talks to one declares it, and
gets a card there without building a page. Built-in MIDI and OSC use the same
calls.

```python
def register(ctx):
    ctx.add_setting("host", label="Switcher's address", default="")
    ctx.add_setting("password", label="Password", type="secret")
    link = ctx.add_connection("switcher", "Video switcher",
                              status=lambda: ("connected", f"Input {state.input}") if state.up
                              else ("waiting", "Looking for it"),
                              settings=["host", "password"])
    ctx.add_trigger("input", "Input changed", connection="switcher",
                    params=[{"id": "input", "label": "Input", "type": "number"}])
    ctx.add_action("cut", "Cut to an input", connection="switcher",
                   params=[{"id": "input", "label": "Input", "type": "number"}],
                   run=lambda values: switcher_cut(values["input"]))

    def service():                              # talks to the switcher
        for line in switcher_lines():
            link.received(line)
            if line.startswith("INPUT "):
                ctx.fire_trigger("input", input=int(line[6:]))

    ctx.add_service("switcher", service)
```

Ids follow the rules for panel ids. The API shows them as
`<extension>.<id>`; a built-in's has no dot (`midi`, `osc_message`).

**A connection.** `ctx.add_connection(id, title, status=, settings=, pair=)`:

| Argument | |
|---|---|
| `status` | Returns a state, `(state, detail)` or `{"state", "detail"}`. States: `connected`; `waiting` (on, with nobody there yet); `off`; `error`. Called on the hub about every two seconds while somebody has the page open, beside the other extensions' statuses: answer from memory, with no network and no `ctx.run_blocking`. |
| `settings` | Keys of the extension's own settings, declared before with `add_setting`, to edit on the card. They stay in Settings → Extensions as well. |
| `pair` | For a device that pairs with more than a setting, such as a bridge with a link button. The card gets a Pair button; pressing it calls `pair()`, which returns `(ok, message)` or `{"ok", "message"}`. It runs on the hub with 30 seconds to finish, one at a time. |

A status that raises, or returns something else, shows as a problem that says
so. One that hasn't answered within a second shows as "Didn't answer within
1 s" and isn't asked again for 10 seconds, then 20, up to 5 minutes, so it
can't slow the page down. Neither affects the other cards.

**Its messages.** The handle `add_connection` returns has
`received(text, note="", ok=True, key=None)` and `sent(...)`, the same. The
card shows the last ten each way. They are kept in memory only, and are gone
after a restart.

- Both can be called from any thread and never raise.
- `note` is shown under the message: who sent it, what it did. `ok=False`
  marks one that failed.
- Messages with the same `key` share one line with a count. Use it for
  a fader or a position, which would otherwise push everything else out.
- The values of the extension's `secret` settings are struck from messages,
  details and trigger values before they reach the browser, the ones they had
  before a change included. That is a safety net. It knows only those
  values, so don't put any other password or token in a message.

**A trigger** is something that can happen. `params` lists the values it
carries, as `{"id", "label", "type"}` with type `text` (default), `number` or
`bool`. `ctx.fire_trigger(id, **values)` says that it happened: the page shows
when it last did, with what values and how many times, and the trigger
editor can bind it to an action (see below).

- Call it once the extension has loaded, not in `register`.
- A value that is left out, or None, wasn't known. One that isn't declared, or
  is of the wrong type, is an `ExtensionError` in the caller, as is a trigger
  that isn't declared.

**An action** is something that can be done. `run(values)` does it, given a
dict of its params, when a trigger bound to it fires or the editor's Test is
pressed. It runs on the hub, in a worker of its own, with 10 seconds
(`extensions.ACTION_TIMEOUT_S`) to finish; one that hasn't is given up on.
Return `(ok, message)` to say how it went; anything else that doesn't raise
counts as done, and an exception is a failure that shows on the binding.
While one run of a binding is going, later firings wait, and only the last
four are kept, so a fast fader ends where it stopped and an action that sets
off its own trigger can't run away. Firings still waiting are dropped when
the binding is changed, turned off or deleted, and when a full blackout
comes in after them. The message an action returns or raises has the
extension's `secret` values struck from it before it is shown, as do the
values Learn fills in from its triggers.

`connection=` on a trigger or an action names the connection, declared before
it, that it belongs to.

**The trigger editor** (Connections, "When this happens, do that") ties a
trigger to an action. A binding names the trigger and the values it must
carry (any left out match anything), and the action with its values: fixed,
or taken from the trigger's (`{"from": "value", "scale": [0, 127, 0, 100]}`
maps a MIDI fader to a percent). Learn fills the trigger in from the next one
that fires; Test runs the action once. The core's own actions (recall a
scene, apply a palette, cue stack GO and Back, timeline GO and stop, effects,
chases, blackout, the grand master) are requests to its own routes as a local
command, so a trigger may do what any local command may. Test needs what its
action needs (`route_capabilities.required`), and saving a binding needs that
too: an extension's action needs `device.admin`. Bindings are stored
in `triggers.json` and saved in show snapshots. The MIDI tab's mappings and
OSC's own addresses keep running beside them.

| Route | |
|---|---|
| `GET /api/bindings` | The bindings, each with its last run, anything it names that isn't declared now (`missing`), and `midi_tab_too` when a MIDI tab mapping answers the same control |
| `POST /api/bindings`, `PUT` / `DELETE /api/bindings/<id>` | Add, replace and delete |
| `POST /api/bindings/test` | Run a binding's action now; values from the trigger use the ones it last fired with |
| `POST` / `GET` / `DELETE /api/bindings/learn` | Wait for the next trigger (30 s), read what came, stop waiting |

`GET /api/connections` answers with all of it:

```json
{"connections": [{"id": "osc", "extension": null, "title": "OSC", "state": "connected",
                  "detail": "UDP 8000 · 3 received", "settings": [], "can_pair": false,
                  "received": [{"at": 1765900000.1, "text": "/blackout 1", "note": "192.168.1.20 · blackout",
                                "ok": true, "count": 1}],
                  "sent": []}],
 "triggers": [{"id": "osc_message", "extension": null, "connection": "osc", "label": "OSC message",
               "params": [{"id": "address", "label": "Address", "type": "text"}],
               "count": 3, "last": {"at": 1765900000.1, "values": {"address": "/blackout"}}}],
 "actions": [{"id": "blackout", "extension": null, "connection": null, "label": "Blackout", "params": []}]}
```

Messages are newest first. `POST /api/connections/<id>/pair` is the Pair
button.

### Tempo sources

The Audio tab has an ordered list of what sets the tempo: MIDI clock, the
mic, tap tempo, a fixed BPM. The first one that is there drives every effect
on tap or audio tempo and every audio-tempo chase; when it drops out, the
next takes over. An extension can add one:

```python
latest = None                               # swapped whole by whatever listens

def register(ctx):
    ctx.add_clock_source("decks", "My decks", snapshot=lambda: latest)

# and when a beat arrives:
latest = {"bpm": 127.9, "beat_at": time.monotonic(), "confidence": 1.0}
```

- **`bpm`**: 10 to 300.
- **`beat_at`**: when a beat fell, in seconds on `time.monotonic()`. Any
  recent beat will do; the core counts on from it. It may be a little ahead.
  Include the delay you know of, so it's the beat people hear.
- **`confidence`**: 0 to 1, 1 if left out. Below 0.05 counts as not there.
- **None** means not there. The core can't tell an old answer from a new
  one, so go back to None (or a confidence of 0) when your source goes quiet.
- `snapshot()` runs on the hub about four times a second, and for each read
  of `GET /api/tempo`. Answer from memory: no I/O, no waiting. What a native
  thread hears goes in one tuple or dict that is swapped whole, never behind
  a lock ([threads](#threads-eventlet-and-the-qlc-loop)).
- One that raises, or answers something else, is passed over, and the Audio
  tab says what went wrong.
- The id is `<ext>.<id>` (returned). A new source isn't used until the user
  adds it to the order, and stays in the order, marked as missing, while the
  extension isn't loaded.
- A source gone for 1.5 s is dropped. One that comes back must stay 2 s
  before it takes over again.

The built-in sources have the same shape (`tempo_sources.py`). Corrections
are spread over the next beat, so lights don't jump. The clock counts beats,
not bars. `GET /api/tempo` has the order, every source and the one driving.

### MIDI timecode

The server leaves timecode and SysEx off on every MIDI input. An extension
that reads timecode turns them on for one:

```python
class Sink:
    latest = None

    def message(self, data, t):      # rtmidi's thread, up to 120 times a second
        ...                          # store it; swap one tuple whole

    def reset(self):                 # the port went, or another was picked
        self.latest = None

ctx.listen_midi_timecode("QLab Timecode", Sink())
```

- Quarter-frames (`0xF1 nn`) and SysEx messages (a full-frame locate is
  `F0 7F <device> 01 01 hh mm ss ff F7`) from that port reach
  `sink.message(data, t)`, with *t* on `time.monotonic()`. Nothing else
  sees them: no MIDI monitor, no Learn, no hub.
- `message` runs on the MIDI library's thread. Store and return: no hub
  calls, no locks, no logging ([threads](#threads-eventlet-and-the-qlc-loop)).
  Do the work in a [service](#background-services) that reads what was stored.
- The port is a name from `GET /api/midi/devices`, found again after a
  replug. One port and one sink for the server; the last call wins, and
  `listen_midi_timecode(None)` stops it.
- To move a cue list with the time, post it to
  `/api/cue_lists/<id>/time` through `ctx.call_core`, as OSC's
  `/cue_list/<id>/time` does ([OSC](OSC.md)). A few times a second is
  enough: the list runs on its own clock between posts and holds half a
  second after they stop. The answer's `state` is `held` while a blackout
  holds the list; only a hand on the list (resume, seek or GO) lets it go.

### Audio effects and readings

An extension can add an audio-reactive effect beside Flash, Colour steps
and the others. It's listed in the Audio tab's Effect picker, can be put
in a cue, and is started like the core's own:
`POST /api/audio/enable {"effect": "<extension>.<id>", "options": {...}}`.

```python
def parse(options):                       # on the hub, when it's picked
    if options.get("speed", 1) <= 0:
        return None, "speed must be above 0"
    return {"speed": options.get("speed", 1)}, None

def start(options, rig):                  # on the hub, once
    return {"speed": options["speed"], "rgb": [f["rgb"] for f in rig["fixtures"] if f["rgb"]]}

def frame(state, audio, now_ms):          # on the QLC+ loop thread, ~33 times a second
    level = int(audio["level"] * 255)
    return [(ch, level) for rgb in state["rgb"] for ch in rgb]

ctx.add_audio_effect("pulse", "Pulse", start=start, frame=frame, parse=parse,
                     hint="Every colour light follows the loudness.")
```

- **`parse(options)`** returns `(options, error)` (or just the options).
  It checks what `options` the Audio tab, a cue or the API sends; without
  it any object is taken. The Audio tab has no fields for an extension's
  options: set them in the extension's own [panel](#ui-panels-through-a-manifest),
  which starts the effect through `ctx.call_core`. Apply on the Audio tab
  sends back the options the running effect has.
- **`start(options, rig)`** runs once, on the hub. *rig* has `fixtures`
  (the ones the effect targets, each `{"id", "name", "groups", "rgb",
  "dimmer", "brightness", "strobe"}`, absolute DMX channels, `rgb` a
  `(red, green, blue)` tuple or None), `groups` (`{name: [fixture ids]}`
  among them) and `base` (`{channel: value}`, the look underneath). What
  it returns is the effect's state. Raising refuses the start, and the
  error is the answer.
- **`frame(state, audio, now_ms)`** returns `[(channel, value), ...]` for
  this frame. It runs **on the QLC+ loop thread** about 33 times a second,
  so keep it quick and pure: no locks, queues, logging, sleeping or
  `call_core` ([threads](#threads-eventlet-and-the-qlc-loop)). Keep what
  changes between frames in the state object. Values are clamped to
  0–255; channels outside the targeted fixtures are ignored; a channel
  left out keeps the value it was last sent. A frame that raises 30 times
  in a row stops the effect.
- The core still does what it does for its own effects: the "when the
  music stops" look on top, Chat's flash limits on the effect's start,
  and putting the look underneath back when the effect stops.

**`ctx.audio_snapshot()`** is what *audio* holds, for a
[service](#background-services) too: a plain dict, cheap and safe from any
thread.

| Key | Holds |
|---|---|
| `on` | Capture is running. |
| `sound` | The latest audio got past the noise gate. |
| `level` | 0–1 loudness, auto-gained. |
| `rms` | Raw RMS of the latest audio, not gained (0 under the noise gate). For loudness over minutes, where `level` drifts back to the middle. |
| `bands` | `{"low", "mid", "high"}`, each 0–1 and auto-gained on its own. |
| `tone` | 0 (bass-heavy) to 1 (bright), smoothed over seconds. |
| `onset` | The last hit: `{"at_ms", "kind", "strength"}`. `at_ms` is a time of day; a new value is a new hit. `kind` is `kick`, `snare` or `other`. |
| `treble_hit_ms` | When the treble last rose sharply (hi-hats, shakers, the top of a clap), as a time of day like `onset.at_ms`; a new value is a new one. Not every hat is found, and not everything found is a hat: about three in four land on a 16th note of the beat. |
| `beat` | `{"position", "bpm", "confidence"}`. `position` counts beats on the beat clock, already the beat offset ahead of the sound (None without a beat). |
| `bar` | `{"offset", "source"}`: the beat of the bar that is the one, as an offset 0–3 into the beat count (`source` `marked`, `heard` or None). |
| `time` | The effect clock, in seconds. |

### Socket.IO

Pages that time things (a tap, a flash) are better served by the page's
Socket.IO connection than by HTTP requests:

- **`latency_ping`** is built in and acknowledged at once:
  `socket.emit('latency_ping', {t: performance.now()}, ack => ...)` gets
  `{t, server_ms}` back, `t` echoed. Time a round trip without a route of
  your own.
- **`ctx.add_socket_handler(event, fn)`** answers `ext.<name>.<event>`
  (returned). `fn(data)` runs on the hub, like a route; what it returns is
  the acknowledgement. The connection is already signed in. Raising answers
  `{"success": false, "error": ...}` and is logged.
- **Origins.** The handshake is accepted from a configured origin
  (`LIGHTS_ALLOWED_ORIGINS` and the built-in names) or from the host the
  page was served from, provided that host passes the same Host check as
  every request. That is the rule writes over HTTP follow. A refused origin
  is logged as `socket_origin_refused`, with the origin.

Two core routes go with these:

- `GET /api/show/running`: `{"running", "cue_stack", "cue_lists"}`. Running
  means a cue stack is on a cue, or a cue list is playing or paused.
- `GET/POST /api/effects/tempo`: set the tap tempo in one go
  (`{"bpm": 128, "phase": 0.25}`, phase optional) and read it back with
  `last_beat_ms` and `server_ms` ([EFFECTS.md](EFFECTS.md#api)).

### Older servers

`paths`, `snapshot`, `snapshot_bytes`, `clock_status`, `on_restore`,
`add_preshow_check`, `add_socket_handler`, `add_connection`, `add_trigger`,
`fire_trigger`, `add_action`, `add_clock_source` and `listen_midi_timecode` are additions to contract
version 1, so `LIGHTS_API` stays 1. An extension that should also load on an
older server checks `hasattr(ctx, "on_restore")` (and so on) first.

### AI providers

Every AI call the core makes goes through a chain of providers. The built-in
ones are Anthropic, OpenAI and Ollama, with the user's own settings from
`.env`. An extension can add another, for example a company gateway or a
proxy on the local network:

```python
ctx.add_ai_provider(
    "gateway",                             # listed as "<extension>.gateway"
    label="Studio gateway",
    wire="anthropic-messages",             # or "openai-chat"
    endpoint=lambda: "https://ai.example.com/v1/messages",
    headers=lambda purpose: {"Authorization": f"Bearer {token()}"},
    available=lambda: token() is not None,  # no network calls here
    tools=True,                            # can it call tools?
    model=None,                            # a model ID, fn(purpose), or None
    meta=lambda replies: {"text": replies[-1].get("x-note", "")},
)
```

| Argument | Meaning |
|---|---|
| `wire` | The request and reply format: Anthropic Messages or OpenAI Chat Completions. |
| `endpoint`, `headers` | Called for each request. `headers` gets the purpose. |
| `available` | Whether to try this provider at all. Answer from what is already on the machine: it runs on request paths. Raising counts as no. |
| `tools` | False keeps it out of Chat and Ask AI. |
| `model` | The model to ask for. None sends the user's configured model for that wire format. The reply's `model` is what the UI shows. |
| `meta` | Gets a list of case-insensitive reply-header mappings, one for each request behind the answer, and returns a small JSON object. Its `"text"` is shown under a Chat reply, an Ask AI answer or a command. On a streamed reply, a comment line `: Name: value` counts as a header. |

**Purposes** name what a request is for: `command` (the one-line request on
the Scenes tab), `summary` (conversation titles), `chat`, `cue_edit` (Ask
AI and Tweak), `scene` (scene generation), and whatever an extension passes
to `ctx.ai_messages()`.

**Order.** With an extension provider registered, the default chain is that
provider, then the user's own (`AI_PROVIDER` / `AI_PROVIDER_FAILOVER`).
Settings → AI models lets the user pick "First choice" and "If that fails"
(`GET/PUT /api/ai/providers`, `~/.qlcplus/ai_chain.json`). With no extension
provider the chain is what `.env` says.

**Failures.** A provider that isn't available is skipped. Otherwise:

| What happens | The core |
|---|---|
| 401 | tries the next provider (for a built-in, 401 is a wrong key and is shown) |
| 402, 403 | tries the next; with none left, shows the provider's message |
| 429, 5xx, timeout, no connection, a reply that can't be read, `headers()` or `endpoint()` raising | tries the next |
| 400, 404, 413 | shows the message and stops |

Send errors in the Anthropic or OpenAI shape (`{"error": {"message": ...}}`):
the message is shown with the provider's label. When nothing answers, Chat
keeps its history, Ask AI leaves the cue as it was and scene generation makes
nothing.

**Calling the AI from an extension.** `ctx.ai_messages()` sends one request
through the same chain, on the hub side:

```python
result = ctx.ai_messages("plan", system="...", messages=[...], tools=[...],
                         max_tokens=4096, tool_choice=None, stream=False, timeout=120,
                         schema=None)
```

Messages and tools use the Anthropic shapes whichever provider answers. Tool
calls come back in `content` and are not run for you. It never raises:

```python
{"success": True, "content": [...], "stop_reason": "end_turn", "usage": {...},
 "model": "...", "provider": "studio.gateway", "provider_meta": {...}, "attempts": []}
{"success": False, "error": "...", "status": 402, "attempts": [...]}
```

`stream=True` streams on the Anthropic Messages and OpenAI Chat wires (long
replies don't hit the timeout between chunks) and still returns the finished
message. On the OpenAI wire the request also sets
`stream_options: {"include_usage": true}`, so `usage` is filled in from the
stream's last chunk. A stream that ends before the reply finishes counts as a
failed attempt, like any other unreadable reply. A provider that only learns
something at the end of the reply (a credit balance, say) can send it as an
SSE comment line, `: Name: value`; those lines reach `meta()` as reply
headers on both wires.

**Structured output.** Pass `schema=` to get a reply that is a JSON document
of a given shape, checked by the provider rather than asked for in the
prompt:

```python
result = ctx.ai_messages(
    "plan", messages=[...],
    schema={"name": "show_plan", "schema": {
        "type": "object", "additionalProperties": False,
        "required": ["title", "bpm"],
        "properties": {"title": {"type": "string"},
                       "bpm": {"type": ["integer", "null"]}}}})
result["parsed"]    # {"title": "Sunset set", "bpm": None}, or None
result["content"]   # the reply as usual: [{"type": "text", "text": "{...}"}]
```

`name` is 1 to 64 letters, digits, underscores or dashes. `parsed` is the JSON
object, or `None` when the text doesn't parse as one (the reply ran out of
`max_tokens`, or the model refused); `content` is always there to inspect. It
is only present when you passed `schema`.

- **OpenAI Chat wire:** sent as `response_format` with `strict: true`. Strict
  mode has rules: every property must be listed in `required`, every object
  needs `additionalProperties: false`, and an optional field is written as a
  union with `null` (`{"type": ["string", "null"]}`) and still listed in
  `required`. The root must be an object. Constraints such as `minimum` or
  `maxLength` may be refused; check the provider's own list.
- **Anthropic Messages wire:** sent as `output_config.format` with
  `type: "json_schema"`. The same shape works (`additionalProperties: false`
  on objects), and the model must support structured outputs.
- **Other providers:** the Ollama built-in has no such parameter. It is left
  out of the chain for that request, and the request is never rewritten to ask
  for JSON in the prompt. When nothing in the chain can do it, the result is
  `{"success": False, "error": "...", ...}`, as it is for a malformed
  `schema`.

`schema` combines with `tools`, `stream` and the other arguments.

### MCP tools

The MCP server runs in its own process, so an extension adds tools through a
second entry point, `lightspi.mcp`, that resolves to `register(mcp, control)`:

```python
def register(mcp, control):
    @mcp.tool()
    def hello_ping() -> dict:
        """Ask the hello extension for its greeting."""
        return control.get("/api/ext/hello/ping")
```

`control` holds the MCP server's helpers (`get`, `post`, `patch`, `delete`,
`q`), so tools call the extension's own routes over HTTP with the same auth
as every other tool. `load_mcp_extensions()` runs in `main()`, before the
server starts; a failure is printed to stderr and skipped. Unlike the Flask
side this is not all-or-nothing: tools registered before a `register` raised
stay registered.

The in-app Chat agent's catalog (`mcp_tools.py`, generated from `server.py`)
does not include extension tools yet. Adding them is a later step: a
`ctx.add_chat_tool()` that feeds `_build_chat_tools()`.

## Licence and activation checks

**An extension checks its own licence. The core never does.** Any check in
open code can be deleted by whoever builds it, so a check in the core would
protect nothing and would put licence logic in the path of the show. The
extension decides, in its own code:

- in `register()`: register nothing, or register only an "activate" panel;
- in its routes: answer `403` with a message the panel shows;
- in a flag: `ctx.add_flag("active", is_activated)`, where `is_activated` is
  the extension's own check, so its panel can switch between "activate" and
  the feature.

Rules that follow from it:

- A licence state never changes what the core does. In particular it never
  stops DMX output, never hides core features and never blocks start-up.
- A licence check that fails (no network, a corrupt file) is the extension's
  error to handle. If it raises out of `register`, the extension is marked
  failed and the core carries on.
- Licence-checking code lives in the extension package. Nothing in
  `control-server/` implements or imports it.

## Failure handling

A broken extension must never stop the core or the lights.

| Where it breaks | What happens |
|---|---|
| Import fails (missing dependency, syntax error, `sys.exit()`) | Status `failed`, `"import failed: ..."`, logged. The core loads on. |
| Wrong `LIGHTS_API` | Status `failed` with both versions named. Nothing of it runs. |
| `register()` raises | Status `failed`. Nothing it declared is mounted. |
| `register()` is slow | It blocks start-up, so it must only declare. Over 1 s is logged as `extension_register_slow`. Do I/O in a service. |
| Invalid declaration (bad panel id, a script outside its prefix, a bad setting type) | `ExtensionError` inside `register()`, so the extension fails as above. |
| Blueprint clash when mounting | Status `failed`, none of its routes or pages exist. |
| A route raises | Flask returns 500 for that request only. |
| A flag callable raises | That flag reads false. |
| A service raises | Status `failed`, error logged through the hub. Not restarted. |
| An event callback raises or is slow | Only its own subscription is affected. See [events](#events). |
| A restore hook raises | Logged and listed as failed in the restore's answer. The restore and the other hooks carry on. |
| A pre-show check raises or answers nonsense | Its line is a warning saying so. It never fails the check. |
| A Socket.IO handler raises | That message is answered `{"success": false, "error": ...}` and logged. |
| A panel's script fails to import or `mount()` throws | The error shows in that panel's tab, card or badge only. The rest of the page is untouched. |
| It hangs the process anyway (an endless CPU loop on the hub) | Not preventable in-process. `LIGHTS_EXTENSIONS=off` or `LIGHTS_EXTENSIONS_DISABLED=<name>` in `.env`, then `sudo systemctl restart lighting-control`. QLC+ keeps the last look throughout. |

Services start last in `init_runtime()`, so an extension can never delay the
QLC+ link, the boot look restore or the show-resume state. The
`/healthz` and `/api/status` payloads ignore extensions, so a failed
extension never turns the systemd watchdog or the pre-show check red.

## Threads, eventlet and the QLC+ loop

These are the core's own rules (see the bridge note above `_qlc_loop` in
`app.py`), restated for code the core does not control:

1. **Never talk to QLC+ directly.** No WebSocket to port 9999, no HTTP to
   QLC+, no `_qlc_*` names. Use `ctx.call_core()` and the documented API
   (`/api/action`, `/api/channel_values`, `/api/scenes/<id>/activate`, ...).
   The Flask process stays the single writer.
2. **Never run code on the QLC+ loop thread** and never schedule work on its
   asyncio loop. The one exception is an
   [audio effect's](#audio-effects-and-readings) `frame`, which the core
   calls there: the same rules as a native thread (4), and quick.
3. **Default services are green threads.** Under eventlet they share one OS
   thread with every request. They may block only on things eventlet
   patches: `time.sleep`, sockets, `requests`/`httpx` over patched sockets.
   CPU work, C libraries that block (serial, USB, audio, some database
   drivers) and long loops without a sleep freeze every request and every
   cue. Wrap those in `ctx.run_blocking(fn, ...)`, which uses
   `eventlet.tpool`.
4. **Native services (`native=True`) are real OS threads.** They must not
   touch green primitives: `threading.Lock`/`Queue` created after the patch,
   the logger, the SSE event bus, Flask, or `ctx.call_core`. Hand results to
   the hub with `ctx.call_on_hub(fn, ...)`, which is fire-and-forget. This is
   the class of bug that froze production in November 2026 (PR #117).
5. **Routes run on the hub,** like every core route: the same rules as
   green services.
6. **Test under a real patch.** `tests/_eventlet_stress.py` shows how. A
   service that blocks the hub shows up as stalled QLC+ calls and in
   `/api/diagnostics/response_times`.

In the planned threading run mode (DESKTOP_APP_OPTIONS.md, Phase 2)
`call_on_hub` and `run_blocking` become direct calls, and extensions that
followed these rules need no change.

## Running with no extensions

A stock install has nothing installed, and that is also the default for
every developer and every test run:

- `GET /api/extensions` returns `{"enabled": true, "extensions": [],
  "panels": [], "pages": [], "flags": {}}`.
- The page adds no tab, no More-sheet entry and no Settings panel; it looks
  exactly as it did before extensions existed.
- No extra thread starts, no event is queued, no file is written.
- The core never branches on whether an extension is installed. A feature in
  this repo works the same with or without extensions, and no core feature
  moves into an extension through this mechanism.

`control-server/tests/conftest.py` sets `LIGHTS_EXTENSIONS=off` so a package
installed in a developer's venv cannot change the test suite.

## Relationship to the host layer

The host layer and extensions answer different questions and stay separate:

| | Host layer (`host.py`) | Extensions |
|---|---|---|
| Question | *Where* is the server running? | *What else* does this install do? |
| How many | Exactly one, chosen at start-up | Zero or more |
| Lives in | The core (this repo) | Separately installed packages |
| Examples | Restart QLC+, system health, logs, data and fixture dirs | Extra routes, tabs, settings, services, MCP tools |

- Extensions don't implement or replace hosts. If a desktop shell needs a
  different "restart QLC+", that is a host implementation in the core.
- The context will gain `ctx.host` (the capability
  flags `/api/status` reports), so an extension can register only where
  it makes sense, for example a service that needs `systemctl` only on the
  Pi host. That is an addition, so `LIGHTS_API` stays 1.
- `ctx.data_dir` follows the host's data dir when the host layer moves it
  off `~/.qlcplus`.
- Both are resolved before the first request: the host first, then
  extensions, so `register()` can read `ctx.host`.

## Security

An extension runs in-process with the server's full rights: installing one
means trusting its author as much as this repo's. The core does not sandbox
it. What the core does guarantee:

- extension routes and pages sit behind the same password gate as core
  routes and the main page;
- panel scripts load only from the extension's own same-origin prefix, never
  from a remote URL;
- settings and the manifest never carry secrets unless an extension puts
  them there (see [Settings](#settings)).

## Not in the prototype

- Cards inside tabs other than Settings, and a Show-mode (`/show`) hook.
- Extension tools in the in-app Chat agent (`ctx.add_chat_tool`).
- `ctx.host`.
- Restarting failed services, and reloading extensions without a restart.
- `deploy.sh` support: extensions are installed on the Pi by hand, into
  `~/control-server-venv` (and `~/mcp-server-venv` if they add MCP tools),
  then `sudo systemctl restart lighting-control lighting-mcp`. The
  control server and the MCP server run from separate venvs, which is why
  the two sides are separate entry-point groups.

## Alternatives considered

- **A plugins folder scanned for `.py` files.** No dependency management, no
  versions, and it mixes extension files with ours. Entry points are the
  standard Python answer and cost nothing.
- **Extensions as separate processes behind a reverse proxy.** Strong
  isolation, but every extension would reimplement auth, need its own
  service unit and port, and still need a manifest for the UI. Worth
  revisiting only if in-process failures become a real problem.
- **An `if extension_installed(...)` check in core features.** Rejected: it
  ties the core to specific extensions and lets an extension's absence change
  core behaviour.
- **Iframes for panels.** Strong isolation, but they lose the template's
  tokens and branding and need their own auth handling. An ES module mounted
  into a div is simpler and fits the no-build UI.
