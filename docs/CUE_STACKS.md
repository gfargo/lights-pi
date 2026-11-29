# Cue stacks

A cue stack is how most shows run: a numbered list of looks you step through
one at a time with **GO**, as the action happens. Each cue fades in over its
own time. Use a [cue list](CONTROL_SERVER_ARCHITECTURE.md) instead for parts
locked to a track (a timeline that runs by itself once started).

## Build one

**Cue lists** tab → **Cue stacks** → **New cue stack**, then **Open** it.

- **Record current look**: set the rig how you want it (scenes, the
  Console, the Stage plan, chat) and press it. The cue stores every fixture's
  channels as they are now.
- **Add cue**: a cue that plays a scene. A scene is read when the cue fires,
  so editing the scene later changes the cue too.

Each cue has:

| Field | |
|---|---|
| **Cue** | Its number. Decimals slot a cue in between: 2.5 runs after 2. |
| **Label**, **Note** | What it is, and what to wait for ("on the line *goodnight*"). The note shows next to Now and Next while you run. |
| **Look** | A scene, or the recorded look. |
| **Fade** | Seconds to crossfade into it. 0 snaps. |
| **Out** | Optional: a different time for levels going down (a slow fade-out under a quick fade-up). |
| **Delay** | Optional: wait this long after GO before fading. |
| **Follow** | Optional: fire the next cue by itself this long after this cue finishes. Chain cues with it. |

Press **Save** after editing. GO saves for you if you forget.

## Run it

- **GO**: fade to the next cue (the first one, if the stack isn't running).
  Pressing GO during a fade starts the next fade from wherever the lights
  have got to.
- **Back**: fade to the previous cue, using that cue's fade time.
- **Go to** on a row jumps straight to that cue.
- **Release**: stop any fade or follow and clear the position. The lights
  stay as they are.

The fade runs on the Pi, so closing the browser or losing the iPad's Wi-Fi
mid-fade doesn't stop it. Moving a channel by hand (Console, a scene, MIDI)
during a fade takes that channel out of the fade. **Blackout** stops a fade
and any follow.

One stack is active at a time: the one that last got GO, Back or a jump.

## From other devices

- **MIDI**: bind a button to **Cue stack GO** or **Cue stack Back** on the
  MIDI tab (see [MIDI.md](MIDI.md)); a foot pedal that sends MIDI notes works
  the same.
- **OSC** (TouchOSC, QLab): `/stack/go`, `/stack/back`, `/stack/release`, and
  `/stack/jump <cue>`; see [OSC.md](OSC.md).
- **Agents (MCP)**: `cue_stack_go`, `cue_stack_back`, `record_cue` and the rest;
  see [MCP_SERVER.md](MCP_SERVER.md).

## API

| Method | Path | |
|---|---|---|
| GET | `/api/cue_stacks` | Stacks, and the active stack's state |
| GET | `/api/cue_stacks/active` | Current and next cue, running fade (`duration_ms`, `elapsed_ms`), `following` |
| POST | `/api/cue_stacks` | Create: `{"name", "description", "cues": [...]}` |
| GET / PATCH / DELETE | `/api/cue_stacks/<id or name>` | Describe, change (name, description, the whole `cues` array), delete |
| POST | `/api/cue_stacks/<id>/record` | Add a cue from the current output: `{"number", "label", "note", "fade", "groups"}`, all optional; an existing number gets its look replaced |
| POST | `/api/cue_stacks/<id>/go` | GO; `{"cue": 12}` jumps to a cue by number or id |
| POST | `/api/cue_stacks/<id>/back` | Back |
| POST | `/api/cue_stacks/<id>/release` | Release |

A cue in the API: `{"number": 2.5, "label": "", "note": "", "look": {"scene_id": "16"}`
or `{"values": {"1": 255}}`, `"fade_ms": 3000, "fade_out_ms": null,
"delay_ms": 0, "follow_ms": null}`. Times can also be given as `"fade": "3s"`.
Cue ids are kept when you renumber, so the running position follows the cue.
Stacks are stored in `cue_stacks.json` next to the workspace.
