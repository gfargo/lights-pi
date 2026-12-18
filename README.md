# Lights Pi

**A professional show controller for DMX lighting, running on a Raspberry Pi.**
Lights Pi puts a fast, fully responsive control surface on top of headless
[QLC+](https://www.qlcplus.org/). It's built touch-first for phones and iPads,
with a full desktop editor for programming: time cues against the song, run the
show from a locked iPad with one big GO, take notes in rehearsal, and let an AI
assistant or any MCP agent drive the rig in plain English.

<p>
  <a href="https://github.com/gfargo/lights-pi/actions/workflows/test.yml"><img alt="Tests" src="https://github.com/gfargo/lights-pi/actions/workflows/test.yml/badge.svg"></a>
  <a href="https://github.com/gfargo/lights-pi/releases"><img alt="Latest release" src="https://img.shields.io/github/v/release/gfargo/lights-pi"></a>
  <a href="https://github.com/gfargo/lights-pi/commits/main"><img alt="Last commit" src="https://img.shields.io/github/last-commit/gfargo/lights-pi"></a>
  <a href="LICENSE"><img alt="License: AGPL-3.0" src="https://img.shields.io/badge/license-AGPL--3.0-blue"></a>
</p>
<p>
  <img alt="Runs on Raspberry Pi 3, 4 and 5" src="https://img.shields.io/badge/Raspberry%20Pi-3%20%7C%204%20%7C%205-C51A4A?logo=raspberrypi&logoColor=white">
  <img alt="QLC+ 4.14" src="https://img.shields.io/badge/QLC%2B-4.14-2D6CDF">
  <img alt="Python 3.11 to 3.13" src="https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-3776AB?logo=python&logoColor=white">
  <img alt="MCP server with 102 tools" src="https://img.shields.io/badge/MCP-102%20tools-6E56CF">
  <img alt="Phone, iPad and desktop" src="https://img.shields.io/badge/UI-phone%20%7C%20iPad%20%7C%20desktop-FF6A1F">
  <img alt="ENTTEC DMX USB Pro" src="https://img.shields.io/badge/DMX-ENTTEC%20USB%20Pro-444">
</p>

[Website](https://lights.griffen.codes/) ·
[Releases](https://github.com/gfargo/lights-pi/releases) ·
[Docs](#documentation) ·
[Quick start](#quick-start) ·
[Setup help](#need-help-setting-it-up)

![Show mode running a cue stack of timelines: the current song and its position, the upcoming cues with countdowns and notes, and a large GO button with Back and Blackout.](docs/images/show-mode.jpg)

---

## Why Lights Pi

QLC+ is a capable lighting engine with a desktop-era interface. Lights Pi keeps
QLC+ as the engine and replaces the way you work with it:

- **Made for every screen.** Touch-first on phones and iPads, with large
  targets, bottom sheets and a locked Show mode, and a full desktop editor with
  keyboard shortcuts, drag editing and undo for programming. Use them side by
  side on the same show.
- **Built around a show.** Cue stacks you run by hand, timelines that run to
  the music, effects that layer on top of a look, and a Show mode made for the
  person on the board.
- **Built in rehearsal.** The current feature set came out of programming and
  running a 12-scene musical with a cast of more than 50. Rehearsal marks, cue
  notes and live editing exist because a director needed a change before the
  scene reset.
- **Fast on modest hardware.** One persistent WebSocket to QLC+, fades computed
  on the Pi, and a single-file UI with no build step. It runs a full show on a
  Raspberry Pi 3.
- **Open to agents.** Every action in the UI is also a tool on a built-in MCP
  server (102 tools), so Claude, ChatGPT, Cursor or your own agent can build and
  run a show.
- **Ready for show day.** A pre-show check, show snapshots, blackout that
  survives a reboot, recovery after a QLC+ restart, and a watchdog on the QLC+
  link.

---

## Features

### Run the show

- **Show mode.** A locked page for an iPad or phone: a large GO, Back, and a
  Blackout you hold to restore. It lists every upcoming cue with its time, a
  countdown and its note. It keeps the screen awake, shows a loud banner if the
  link drops, and takes Bluetooth page-turner pedals.
- **Cue stacks.** Numbered cues taken one at a time with GO, each with its own
  fade in, fade out, delay and follow. A cue can be a scene, a palette, an
  effect or a whole timeline, so one stack holds the show's running order.
- **♪ Music.** Tick it in Show mode and the song for the running timeline plays
  in that browser, following GO, Blackout and Resume.
- **Resilience.** After a restart the stack comes back on the right cue and
  Show mode offers to resume running effects and timelines where they paused.

See [docs/CUE_STACKS.md](docs/CUE_STACKS.md) and [docs/PRESHOW.md](docs/PRESHOW.md).

### Program to the song

![The timeline editor for one song: a waveform, a row of palette cues, an effect in its own lane below, a yellow rehearsal mark reading "No blackout here", and the rehearsal notes list.](docs/images/timeline.jpg)

- **Timelines.** Attach a song, see its waveform, and place cues against it.
  Effects get their own lanes under the looks, so you can see what runs under
  what. Drag a cue to move it or drag its edge to change its fade.
- **Edits like a DAW.** Space plays and pauses, the arrow keys nudge, `[` and
  `]` step between cues, and ⌘Z or Ctrl Z undoes any edit, 100 steps back,
  past a save.
- **Suggest cues.** The song is analysed in the browser for drops, builds,
  pull-backs, hits, section changes, tempo, bars and 4-bar phrases. Choose what
  each kind of moment does and keep the suggestions you like.
- **Section info.** Shift-drag across the waveform (or press **⟷ Section
  info**, then drag) and press **Get info** for that stretch's BPM, beats and
  downbeats, loudness, mix and key. Put a cue on every beat or bar of it.
- **Rehearsal marks and cue notes.** Press **M** during a run to drop a mark
  with a note at that moment. Marks become a to-do list on the timeline, and
  cue notes show in Show mode for whoever runs the board.
- **Virtual rig.** Play a timeline or a stack in 2D on the stage plan or in 3D
  with beams, with the song, without touching the real lights.
- **Ask AI on a cue.** Describe the change ("colder and sudden on the strings")
  and review it field by field before you apply it. One undo reverts it.

![Suggested cues marked under a song's waveform by kind: kick, drop, build, hit and pull-back.](docs/images/suggest-cues.jpg)

See [docs/AUDIO_CUE_SUGGESTIONS.md](docs/AUDIO_CUE_SUGGESTIONS.md) and
[docs/VIRTUAL_RIG_PREVIEW.md](docs/VIRTUAL_RIG_PREVIEW.md).

### Build and adjust looks

![The Console in its compact layout: a grand master fader and five fixture cards named L1 to L5 in stage order, each tinted with the colour its light is putting out.](docs/images/console.jpg)

- **Console.** Faders for every channel, labelled from the fixture's own
  `.qxf` definition. Fixtures appear in stage order under the names you give
  them, each card tinted with the colour its light is putting out.
- **Fixture profiles.** Write a `.qxf` definition for a light QLC+ doesn't
  know, or fix one it gets wrong, trying each channel on the fixture as you
  go. Starts from scratch, a library copy, an imported `.qxf`, or a search of
  the Open Fixture Library. A saved-over or deleted profile can be restored.
- **Grand master.** One fader dims the whole rig, through the dimmer where a
  fixture has one and through its colour where it doesn't.
- **Scenes and palettes.** Crossfade scenes over their own fade time, save the
  current look as a scene, or update a palette from the rig. Cues that use a
  palette play the new levels on their next GO.
- **Look editor.** Edit a scene or palette fixture by fixture with the rig
  showing it, or edit blind without touching the stage.
- **Effects.** Dimmer waves, rainbows, colour fades and colour cycles across 2
  to 16 colours, running on top of the look and stopping cleanly back to it.
- **Stage plan.** Draw the room with every fixture in its live colour, add a
  floor-plan image, and aim commands at the fixtures you pick. Line a
  selection up (left, centre, right, back, middle, front) or space it evenly,
  snap drags to a grid, type an exact X, Y or aim, set it on a line, arc or
  semicircle, mirror it, set the gap between fixtures, aim it all at one
  spot, and undo any change to the plan with ⌘/Ctrl Z. Mark the stage edge
  and the audience (the virtual rig draws it too), and lock the layout for the
  show on every device.
- **Groups.** Name zones like key, fill and back, or stage left and stage right,
  and aim any command at them.

![Palette rows with colour chips and Apply, Edit, Update and Rename buttons, and a confirmation toast after an update.](docs/images/palettes.jpg)

See [docs/EFFECTS.md](docs/EFFECTS.md).

### On every screen

The whole UI is one responsive app, so every device on the network sees the same
show, live.

- **Phones.** A bottom tab bar, a full-width Blackout, thumb-sized controls, and
  pickers that open as bottom sheets with a colour swatch for every scene,
  palette and chase.
- **iPads and touch screens.** Show mode locks the page to the show: a large GO,
  Back, a Blackout you hold to restore, the screen kept awake, a loud banner if
  the link drops, and Bluetooth page-turner pedals for hands-free GO.
- **Desktop.** A full timeline editor with a waveform, drag and edge-drag
  editing, keyboard control (Space, arrows, `[` `]`, N, P, V, F), ⌘Z undo, and
  tooltips on every icon button.
- **All at once.** Run the board from an iPad while you program on a laptop and
  check levels from your phone. Every device talks to the same Pi, pickers
  fetch the latest list each time they open, and a live event stream keeps
  status current, so a palette saved on a phone shows up on the laptop.

<p align="center">
  <img src="docs/images/picker-phone.png" width="320" alt="A phone showing the scene picker as a bottom sheet, each scene with a row of colour chips, one per fixture.">
</p>

### Control it from anywhere

- **Chat.** A conversation tab where the assistant uses the same tools as MCP
  agents and plans multi-step changes ("set up three-point lighting and save
  it as photoshoot"). Conversations are stored on the Pi. A **Chat tools**
  setting limits it to a safe Operator set by default.
- **MCP server.** A Streamable HTTP endpoint on port 5001 with 102 tools and a
  workspace resource. Point Claude Desktop, Cursor or your own agent at
  `http://lights.local:5001/mcp`. An [Agent Skill](skills/README.md) teaches
  agents to use the rig well.
- **MIDI and OSC.** Learn MIDI controls by moving them, run GO and Back from a
  pedal, and drive the rig from TouchOSC or QLab, with feedback. Timelines can
  follow QLab's clock.
- **Stream Deck and Companion.** A [Bitfocus Companion module](integrations/companion/README.md)
  puts scenes, cue stack GO and Back, flashes, tap tempo and the grand master on
  Stream Deck, X-keys or Loupedeck keys, lit by what's live on the rig.
- **Audio react.** A USB mic can flash lights on kicks and snares, colour them
  by loudness, split bass, mids and highs across fixtures, or lock effects to a
  beat clock.
- **AI providers.** Anthropic, OpenAI or a local Ollama model, set in `.env`.

See [docs/MCP_SERVER.md](docs/MCP_SERVER.md), [docs/MIDI.md](docs/MIDI.md),
[docs/OSC.md](docs/OSC.md) and [docs/AUDIO_REACTIVE.md](docs/AUDIO_REACTIVE.md).

### Check it before the doors open

- **Pre-show check.** One page covering the QLC+ link, DMX read-back on an
  unused channel, response times, missing scenes or palettes behind any cue,
  SD card health, the clock, brown-outs, and whether the show has changed since
  its last snapshot.
- **Show snapshots.** Save and restore the show in one step (songs stay on the device; a restore says when one doesn't match).
- **Recovery.** If QLC+ restarts, the look comes back on every channel, running
  effects included. A watchdog restarts QLC+ only when the link can't recover
  on its own.
- **Remote access.** Optional HTTPS on the local network, and HTTPS over
  Tailscale from anywhere. An optional shared password covers the UI, Chat and
  MCP. QLC+'s own page has no login, so setup
  [closes its port](docs/OPERATIONS.md#qlcs-own-web-page-port-9999) to the
  network.

---

## How it fits together

```
   Browser, phone, iPad       MCP agents              AI providers
              │          (Claude, Cursor, ...)   (Anthropic, OpenAI, Ollama)
              ▼                    ▼                        │
   ┌──────────────────────────────────────────────┐        │
   │ Raspberry Pi                                  │        │
   │                                               │        │
   │  MCP server :5001 ──HTTP──┐                   │        │
   │                           ▼                   │        │
   │  Control server :5000  (Flask, gunicorn) ◄────┼────────┘
   │   UI, Show mode, timelines, cue stacks,       │
   │   effects, fades, chat, MIDI, OSC, audio      │
   │                           │ one persistent WebSocket
   │                           ▼                   │
   │  QLC+ headless :9999                          │
   └───────────────────────────┬───────────────────┘
                               │ USB
                     ENTTEC DMX USB Pro ──DMX──▶ fixtures (wired or wireless)
```

The control server is the only thing that writes to QLC+. The MCP server is a
thin, stateless wrapper over the control server's API, so either can restart
without losing the look. Details are in
[docs/CONTROL_SERVER_ARCHITECTURE.md](docs/CONTROL_SERVER_ARCHITECTURE.md).

| Software | Role |
| --- | --- |
| Raspberry Pi OS Lite (Bookworm or Trixie) | OS. The reference Pi runs Trixie with Python 3.13. |
| QLC+ 4.14 | Lighting engine and DMX output |
| `lighting-control` | Flask control server under gunicorn with one eventlet worker |
| `lighting-mcp` | FastMCP server on port 5001 |
| nginx, Avahi, ufw, systemd | Landing page and HTTPS proxy, `lights.local`, firewall, services |

---

## Hardware

| Device | Notes |
| --- | --- |
| Raspberry Pi 3B, 3B+, 4 or 5 | A Pi 3 runs a full show; a 4 or 5 has more headroom. Pi 5 support is new and not yet tested on hardware |
| microSD card, 16 to 32 GB | |
| ENTTEC DMX USB Pro | USB to DMX interface |
| DMX fixtures | Anything with a QLC+ fixture definition |
| Wireless DMX (optional) | For example a Chauvet D-Fi Hub |
| The official power supply for your Pi | Under-voltage shows up as brown-outs, which the pre-show check counts. A Pi 5 needs the 27 W supply for full USB power |

---

## Quick start

### 1. Prepare the SD card

Use [Raspberry Pi Imager](https://www.raspberrypi.com/software/):

| Setting | Value |
| --- | --- |
| OS | Raspberry Pi OS Lite (64-bit for Pi 4 and 5, 32-bit for Pi 3) |
| Hostname | `lights` (must match `PI_HOSTNAME` in `.env`) |
| SSH | Enabled |
| Username | `pi` |
| Wi-Fi | Your network |

### 2. Configure and provision

```bash
cp .env.example .env    # then edit it

WIFI1_SSID="SetupNet" WIFI1_PSK="setup-pass" \
WIFI2_SSID="StudioNet" WIFI2_PSK="studio-pass" \
./lightsctl.sh setup-full

./lightsctl.sh doctor
./lightsctl.sh test-dmx
```

### 3. Install the control server and MCP server

```bash
./lightsctl.sh control-install   # control UI on :5000
./lightsctl.sh mcp-install       # optional, MCP on :5001
```

Add `AI_PROVIDER` and `AI_API_KEY` to the Pi's `.env` for Chat, Ask AI and
scene generation. Everything else works without them. Set
`AI_PROVIDER_FAILOVER=anthropic,openai` (with a key for each) to fall back to a
second provider; an [extension](docs/EXTENSIONS.md#ai-providers) can add its
own.

### 4. Open it

Go to `http://lights.local:5000` on any device on the network. For HTTPS
without browser warnings, run `./lightsctl.sh setup-ssl`. QLC+'s own page, for
patching fixtures and designing a workspace, is `./lightsctl.sh open-web`.

### Updating

```bash
git pull origin main
bash scripts/deploy.sh
```

`deploy.sh` syncs the code to the Pi, restarts the services and waits for the
health check. Hard-refresh open browsers afterwards (⌘⇧R or Ctrl⇧R).
`./lightsctl.sh update` only upgrades the Pi's OS packages.

---

## Documentation

| Topic | Guide |
| --- | --- |
| Running an install: commands, configuration, hardware, backups | [docs/OPERATIONS.md](docs/OPERATIONS.md) |
| Fixing problems | [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) |
| Cue stacks and Show mode | [docs/CUE_STACKS.md](docs/CUE_STACKS.md) |
| Pre-show check | [docs/PRESHOW.md](docs/PRESHOW.md) |
| Effects | [docs/EFFECTS.md](docs/EFFECTS.md) |
| Suggested cues from a song | [docs/AUDIO_CUE_SUGGESTIONS.md](docs/AUDIO_CUE_SUGGESTIONS.md) |
| Virtual rig | [docs/VIRTUAL_RIG_PREVIEW.md](docs/VIRTUAL_RIG_PREVIEW.md) |
| Audio react | [docs/AUDIO_REACTIVE.md](docs/AUDIO_REACTIVE.md) |
| MIDI | [docs/MIDI.md](docs/MIDI.md) |
| OSC, TouchOSC and QLab | [docs/OSC.md](docs/OSC.md) |
| Bitfocus Companion (Stream Deck) | [integrations/companion/README.md](integrations/companion/README.md) |
| MCP server | [docs/MCP_SERVER.md](docs/MCP_SERVER.md) |
| AI scene generation | [docs/AI_SCENE_GENERATION.md](docs/AI_SCENE_GENERATION.md) |
| Branding: name, colour, logo, CSS | [docs/CUSTOMIZATION.md](docs/CUSTOMIZATION.md) |
| Remote access with Tailscale | [docs/TAILSCALE.md](docs/TAILSCALE.md) |
| Wi-Fi reliability | [docs/WIFI_RELIABILITY.md](docs/WIFI_RELIABILITY.md) |
| Show-night power, network and read-only filesystem | [docs/SHOW_NIGHT_HARDWARE.md](docs/SHOW_NIGHT_HARDWARE.md) |
| Testing on the real rig | [docs/RIG_RUN_SHEET.md](docs/RIG_RUN_SHEET.md) |
| Building the SD card image (Pi 4 and 5) | [image/README.md](image/README.md) |
| Control server internals | [docs/CONTROL_SERVER_ARCHITECTURE.md](docs/CONTROL_SERVER_ARCHITECTURE.md) |
| Roadmap | [docs/ROADMAP.md](docs/ROADMAP.md) |

Long-form guides also live on the [wiki](https://github.com/gfargo/lights-pi/wiki).

---

## Recent releases

The [releases page](https://github.com/gfargo/lights-pi/releases) has every
release with full notes.

**v2.48.0: Stage arranging.** Line fixtures up, space them evenly, put them
on a line, arc or semicircle, mirror them, and aim them all at one spot, with
undo for every change. Lock the layout for a show and mark the stage edge.
Tablets opened by IP address keep the flash link.

**v2.47.0: Section info.** Select a stretch of a timeline's song and press
Get info for its tempo, beats and downbeats, loudness, mix and key, worked out
in the browser. One click puts a cue on every beat or bar of it.

**v2.46.0: Cues move with the song.** Change a timeline's "Song starts at"
and the editor offers to move every cue by the same amount, so the cues stay
in time with the music. ⌘/Ctrl Z puts them back.

**v2.45.0: Music remembered.** Show mode keeps the ♪ Music tick for 24 hours,
and keeps downloaded songs in the browser for a day, so a reload mid-show
plays at once. The next-cue flag also has room from the timeline line above
it.

**v2.44.1: The waveform stands on the progress bar.** Show mode's song waveform
now rises from the progress bar, and a flag at the next cue counts down to it.
The controls are unchanged.

**v2.44.0: Show mode after a full rehearsal.** Show mode downloads every song
before it plays, so a busy Pi or a Wi-Fi drop can't stall the music. While
♪ Music is ticked, the running song's waveform shows under the progress bar
with a tick at each cue; turn it off under Settings → Show mode. Stacks of long
songs load fast on a Pi 3, and extensions can set the accent colour.

**v2.43.0: Flash buttons, fixture profiles and the Pi 5.** Hold a group at
full while a button is down and let go back to the look underneath, from the
UI, OSC or MCP. Create and edit fixture profiles in the browser with a live
channel test. Adds Raspberry Pi 5 support, a flashable SD card image, a preview
mode that sends no DMX, and LAN hardening for installs without a password.

**v2.42.0: Moving shows between devices.** Restoring a show snapshot keeps the
device's own DMX output setup, and snapshots carry the custom fixtures the
show uses. Extensions can add Settings cards and header badges.

**v2.41.0: Extensions.** Installed Python packages can add routes, UI tabs,
settings, feature flags, background services and MCP tools. A broken one is
skipped without affecting the show, and with none installed nothing changes.
See [docs/EXTENSIONS.md](docs/EXTENSIONS.md) and `examples/hello-extension`.

**v2.40.0: Effects that fade on their own.** An effect can have its own fade
in and fade out, used by the Tools tab's Start and Stop, timeline cues left
blank, cue stacks, MIDI and OSC. While one fades out, Stop now skips the rest.
The timeline draws a stop's fade-out as a wedge that ends exactly when the fade
does.

**v2.39.0: No more stutters.** The timeline's song starts with the lights on
Go, Jump and Resume, status polls no longer pull it around, and it downloads
whole instead of streaming from the Pi in pieces. Effects can fade out to the
look underneath, and the timeline draws a stop's fade-out at its full length.

**v2.37 and v2.38: Effects and looks.** A Waterfall effect rolls a band of
light across the rig. Effects can fade in. Ask AI can tweak a cue's palette or
scene, and the level editor saves a copy with Save as new. An Edit effect
drawer opens from the timeline, and groups can be deleted from the Stage tab.

**v2.36.0: Lights before the song.** A timeline's "Song starts at" setting lets
the lights run for a lead-in before the music comes in. A fade at the end of a
timeline plays out in full instead of stopping with the song. Starting from the
middle of a cue no longer fades it in again. Cue stack notes show in full in
the editor and in Show mode.

**v2.35.5: Music at full quality.** The timeline's ♪ With music and Show
mode's ♪ Music play the song at normal speed, exactly as uploaded. They used
to nudge its speed many times a second to stay in step with the lights, which
made the browser time-stretch the audio and crunch the music. A real gap now
gets one seek instead.

**v2.35.4: Quieter logs while QLC+ is down.** The effect, audio and cue stack
loops log one line when QLC+ writes start failing, a reminder every 30 seconds,
and one line when they work again. A 7-second QLC+ restart used to write about
135 lines; now it writes two.

**v2.35.0 to v2.35.3: Running a show.** A cue stack can run whole timelines, so one stack
holds the running order, and ♪ Music in Show mode plays each song in step with
the lights. Timelines run to the end of their song. The look comes back after a
QLC+ restart with an effect running. Toasts, URLs that reopen what you had
open, and icons on palette actions.

**v2.34.0: Rehearsal tools.** Show mode lists every upcoming cue with times,
countdowns and notes. Rehearsal marks, cue notes, ♪ With music, a grand
master, live colour tints, edge-drag re-timing, fixture-by-fixture look editing,
and stage order and names everywhere.

**v2.32 and v2.33: Check and Settings.** Diagnostics split into Check and
Settings with jump links, the wireless transmitter setting moved to Settings,
and live colours in every group picker.

**v2.31.0: On the beat.** A beat clock keeps effects on the beat. Song analysis
finds bars and phrases, Ask AI edits a single cue, and pickers show colours.

**v2.29 and v2.30: Programming to the song.** Timeline keyboard control and
undo, song sections, Snap to the music, and the vibrate flash.

---

## Development

```
control-server/   Flask app, the single writer to QLC+
  app.py          routes, QLC+ link, timeline runner, chat agent
  templates/      index.html: the whole UI, HTML + CSS + vanilla JS, no build step
  static/js/      pure browser modules with node tests
  tests/          pytest suite, integration tests, eventlet stress test
mcp-server/       FastMCP server
scripts/          provisioning, services, deploy
lightsctl.sh      workstation CLI for the Pi
docs/             guides and architecture
```

```bash
cd control-server
pip install -r requirements-dev.txt
python -m pytest -q
node --test tests/js/
```

CI runs ruff and about 2,500 pytest tests on Python 3.11, 3.12 and 3.13 (the
Pi runs 3.13), node tests for the browser modules, a syntax check on the
inline UI script, a backup and restore smoke test, and an HTML tag balance
check. Contributor conventions are in [CLAUDE.md](CLAUDE.md).

To develop without a rig, run the control server with `MOCK_DMX=1`.

---

## Need help setting it up?

I offer setup, installation and consulting for lights-pi: planning the rig and
what to buy, getting it running on your Pi with your fixtures patched, and
help afterwards. See [griffen.codes/consulting](https://griffen.codes/consulting/).
The software stays free and open source either way.

---

## License

Copyright (C) 2025–2026 Griffen Fargo ([@gfargo](https://github.com/gfargo)).

lights-pi is free software: you can redistribute it and/or modify it under
the terms of the GNU Affero General Public License, version 3 (AGPL-3.0), as
published by the Free Software Foundation. See [LICENSE](LICENSE).

In short: you can run, study, change and share it. If you distribute a
modified version, or let people use one over a network, you must offer them
its source code under the same licence.

The Bitfocus Companion module in `integrations/companion/` is licensed
separately under the MIT License; see its own LICENSE file.
