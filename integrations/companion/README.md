# Lights Pi module for Bitfocus Companion

Buttons for Stream Deck, Stream Deck+, X-keys, Loupedeck and anything else
[Bitfocus Companion](https://bitfocus.io/companion) drives, with live
feedback from the rig. The module talks to the Lights Pi control server (the
web UI's port, 5000 by default) over its HTTP API, and listens to the
server's live event stream (`/api/events`) so keys light up when their look,
effect, chase, flash or cue stack is live, whoever started it.

It is built on `@companion-module/base` 1.12, so it runs on Companion 4.0 and
later.

## What you get

**Actions**

| Action | Does |
|---|---|
| Scene: recall | Recall a scene, with its own fade or one you give |
| Palette: apply | Put a palette's levels on the rig, snapped or faded |
| Effect: start / stop / toggle | One effect; **Effect: stop all** stops every one |
| Cue stack: GO / Back / release | Step a cue stack, with each cue's own timing |
| Cue list: go / stop / toggle | Play or stop a timed cue list |
| Chase: start / stop / toggle | A QLC+ chase |
| Flash: press / release | Hold a group (at a level, optionally solo) or a palette while the key is down |
| Flash: release all | Let go of every flash |
| Tap tempo | Tap on the beat; effects set to tap tempo follow |
| Blackout | The whole rig, or chosen groups |
| Grand master | Set, raise, lower, or toggle between 0 and 100% |

Every picker lists what the rig has, and you can also type a name or id. A
button made on one rig works on another with the same names.

**Feedbacks** (each turns a key on): connected; scene is live (the last one
recalled); effect running; chase running; flash held; cue stack active; cue
list running; cue stack blackout; grand master below a level.

**Variables** (`$(lights-pi:…)`, using your connection's label):

| Variable | Value |
|---|---|
| `connection` | `connected`, `connecting`, `disconnected` or `auth_failed` |
| `qlc_connected` | whether the server has QLC+ |
| `scene` | the last scene recalled |
| `stack`, `cue_current`, `cue_next` | the active cue stack, its current and next cue (number and label) |
| `cue_current_number`, `cue_current_label`, `cue_next_number`, `cue_next_label` | the same, split |
| `bpm` | the tempo effects follow (shared tempo, else tap, else the mic) |
| `bpm_tap`, `bpm_audio` | the tap tempo, and the BPM the mic hears |
| `grand_master`, `grand_master_value` | the grand master in percent, and 0–255 |
| `effects_running`, `cue_lists_running`, `flashes_held` | what's running now |

**Presets** — a page built from the rig: a key per scene, palette, effect,
chase and cue list; a held flash per group and palette; GO, Back, release and
a now-playing key per cue stack; and tap tempo (showing the BPM), blackout,
grand master and status keys. Drag them onto a page from the Presets tab. The
presets refresh when you add scenes or stacks on the server (lists are re-read
when the server says they changed, and every 10 refreshes).

## Connection settings

| Setting | |
|---|---|
| Host | The Pi's name or address, e.g. `lights.local`, `192.168.1.40`, or its Tailscale name |
| Port | `5000` unless you changed `CONTROL_PORT` |
| HTTPS | Only if you put the server behind TLS |
| Password | The server's `LIGHTS_PASSWORD` (what you sign in to the web UI with). Leave it empty if the server runs in open mode |
| Refresh lists every | How often to re-read the running cue lists and the mic's BPM (seconds) |

The password goes to the server as `Authorization: Bearer …`, the same way
the MCP server signs in. If it's wrong the connection shows **Bad config:
Wrong or missing password** and stops trying: the server locks an address out
after five wrong passwords in a minute, so the module never retries one.
Fix the password and save to reconnect.

If the network drops, the module reconnects by itself (after 1, 2, 4, 8, then
every 10 seconds), and a stream that goes quiet for 40 seconds counts as
dropped. When the module is disabled or Companion quits, it lets go of any
flash it is holding.

## Load it as a developer module

Companion loads modules from a folder you point it at, and reloads them when
the files change.

1. Build the module (Node 22, the version Companion runs modules on):

   ```bash
   cd integrations/companion
   npm install
   npm run build
   ```

2. In the Companion launcher window, open the settings (the cog) and set
   **Developer modules path** to the `integrations` folder of this repo (the
   folder that *contains* `companion/`). Each folder in that path is a module.
   Running Companion headless, pass `--extra-module-path <path>` instead.

3. Restart Companion if it asks, open the admin page, and add a connection:
   search for **Lights Pi**. Fill in the host, port and password.

4. The connection turns green once it's connected. Open **Presets → Lights
   Pi** for the ready-made buttons.

After you change the source, run `npm run build` again (or `npx tsc -w -p .`
while you work); Companion picks up the new build and restarts the module.

## Develop and test

```bash
npm test             # build, then the unit tests (node --test)
```

The unit tests cover the event-stream parser, the API client, how each server
event changes the state, the variables, the actions' requests and the
presets. They need no server.

Against a server — use a mock rig, since these recall scenes, press GO and set
the grand master:

```bash
# in control-server/, a mock rig on port 5791 (MOCK_DMX: see CONTRIBUTING.md)
MOCK_DMX=1 AI_PROVIDER=none CONTROL_PORT=5791 LIGHTS_PASSWORD=test gunicorn -c gunicorn.conf.py -b 127.0.0.1:5791 app:app

# in integrations/companion/
LIGHTS_PI_URL=http://127.0.0.1:5791 LIGHTS_PI_PASSWORD=test npm run test:live
node scripts/fake-companion.mjs http://127.0.0.1:5791 test
```

`test:live` drives the actions and checks the events come back.
`fake-companion.mjs` starts the built module the way Companion does (a child
process over Companion's IPC), subscribes feedbacks, runs actions and checks
the status, variables and feedbacks the module reports — a quick check that
it loads and works before you open Companion.

## Layout

```
companion/manifest.json  What Companion reads to load the module
src/main.ts              The module: connection, event stream, polling
src/actions.ts           Actions
src/feedbacks.ts         Feedbacks
src/presets.ts           The preset page (pure)
src/state.ts             Rig state, how each event changes it, variables (pure)
src/sse.ts               Event-stream parser (pure) and client
src/api.ts, catalog.ts   HTTP client and the lists the pickers show
test/                    node --test suites
scripts/fake-companion.mjs  Boots the module over Companion's IPC, for testing
```

## License

This folder, the Companion module, is licensed under the MIT License: see
[LICENSE](LICENSE). Bitfocus asks for MIT for modules shipped with Companion.
The rest of Lights Pi stays under the AGPL-3.0 licence in the repository root.
