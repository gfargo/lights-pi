# Effects

Movement on top of a look (#146): a wave across the front line, a slow
rainbow, a pulse on the beat. Effects are saved with a name, run on the Pi
(the single writer to QLC+), and can run several at once on different
fixtures. Stopping one puts its channels back to the look underneath.

Make, edit and run them under **Effects** on the **Tools** tab; **Edit** on a
running effect applies the change straight away.

## Types

| Type | What it does | Channels |
|---|---|---|
| Dimmer wave | A smooth dip and rise | Each fixture's dimmer, or its colour channels when it has no dimmer (scaled together, so the colour keeps its hue) |
| Dimmer pulse | A quick flash that decays | Same as the wave |
| Rainbow | Cycles through the hues | RGB fixtures only |
| Two-colour fade | Fades between two colours | RGB fixtures only |

Strobe stays where it is, on the Tools tab.

## Settings

- **Speed:** one cycle lasts **beats per cycle** beats. The tempo is a set
  **BPM**, **tap tempo** (press **Tap** on the beat), or the **audio BPM**
  from the Audio tab; tap and audio fall back to the set BPM until they
  have a tempo. Changing tempo doesn't make the movement jump.
- **Size:** how deep it goes. A dimmer wave at 100% dips to dark; at 50% it
  dips to half the look.
- **Spread:** 0 moves every fixture together; 1 spreads one whole cycle
  across the line, so the movement travels from one end to the other.
- **Order:** the direction the spread runs: left to right on the Stage plan
  (fixtures without a position go last), or fixture order. **Reverse**
  (API/MCP) flips it.

Dimmer effects work from the look underneath: a fixture at 60% waves
between dark and 60%. A fixture that's dark underneath waves from full, so
the effect still shows.

## How they combine with everything else

- A scene, the Console, MIDI or a palette changing a channel under an
  effect changes the look underneath; the effect keeps moving on top.
- A cue stack fade does the same: the cue fades the look underneath while
  the effect keeps running.
- **Blackout** stops every effect.
- Two effects on the same channel: the one started last wins.

## Starting and stopping

- **Tools tab:** Start, Stop, Stop all.
- **Cue stacks:** a cue can start and stop effects when it's fired:
  `"effects_start": ["Front wave"]`, `"effects_stop": ["Rainbow"]` or
  `"effects_stop": "all"` (API/MCP).
- **Cue lists:** the `start_effect` and `stop_effect` actions, with
  `{"effect": "Front wave"}` (no effect stops them all).
- **OSC:** `/effect/<name>` starts it (a 0 stops it, so a TouchOSC toggle
  works) and `/effects/stop` stops them all. The Tools tab shows each
  effect's address.
- **MIDI:** bind a button to **Effect on/off** on the MIDI tab.
- **Agents (MCP):** `list_effects`, `create_effect`, `start_effect`,
  `stop_effect`, `delete_effect`. **Chat:** "start the front wave".

## API

| Method | Path | |
|---|---|---|
| GET | `/api/effects` | Saved effects, which are running, tap and audio tempo |
| POST | `/api/effects` | Save one (`name`, `type`, `groups`/`fixtures`, `speed: {mode, bpm}`, `beats`, `size`, `spread`, `order`, `reverse`, `colors`; `start: true` runs it) |
| PATCH / DELETE | `/api/effects/<id or name>` | Change (a running effect picks it up at once) / delete |
| POST | `/api/effects/<ref>/start`, `/stop` | Start (or restart) / stop one |
| POST | `/api/effects/stop` | Stop them all |
| POST | `/api/effects/tap` | Tap tempo: call on every beat |

Effects are saved in `effects.json` next to the workspace and included in
show snapshots.
