# Effects

Movement on top of a look (#146): a wave across the front line, a slow
rainbow, a pulse on the beat, a slow drift through blues and greens. Effects are saved with a name, run on the Pi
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
| Colour cycle | Crossfades slowly through a loop of colours, such as blues, teals and greens | RGB fixtures only |

Strobe stays where it is, on the Tools tab.

## Settings

- **Speed:** one cycle lasts **beats per cycle** beats. The tempo is a set
  **BPM**, **tap tempo** (press **Tap** on the beat), or the **audio BPM**
  from the Audio tab; tap and audio fall back to the set BPM until they
  have a tempo. Changing tempo doesn't make the movement jump.
  Tap and audio follow the beat itself, not just its speed: a cycle starts
  on a beat (the last tap, or a beat the mic heard), and the effect keeps
  to the beats as the music drifts. A correction is spread over the next
  beat, so the movement speeds up or slows down a little rather than
  jumping.
- **Size:** how deep it goes. A dimmer wave at 100% dips to dark; at 50% it
  dips to half the look.
- **Spread:** 0 moves every fixture together; 1 spreads one whole cycle
  across the line, so the movement travels from one end to the other.
- **Order:** the direction the spread runs: left to right on the Stage plan
  (fixtures without a position go last), or fixture order. **Reverse**
  (API/MCP) flips it.

## Colour cycle

A slow, continuous rotation through 2–16 colours: each colour holds, then
crossfades to the next, and the last fades back to the first.

- **Colours from:** a list of colours you pick, or **colour palettes**
  (Palettes on the Cue stacks tab; colour and full-look palettes both
  work). With palettes, each fixture takes its own levels from the palette,
  so a palette that sets the front teal and the back green keeps that
  split as it cycles. A fixture the palette doesn't cover takes the
  palette's colour on the first fixture it does cover. Palettes are linked
  by id, so renaming one keeps the effect; changing a palette's levels
  takes effect the next time the cycle starts (or is saved).
- **Speed:** **Time per colour**, from half a second to an hour
  (seconds or minutes), or a tempo like the other effects, where **beats
  per colour** sets each step.
- **Hold at each colour:** the share of each step that sits on the colour
  before fading on. 0% fades all the time; 50% with 2 minutes a colour
  holds for a minute, then fades for a minute.
- **Each fixture:**
  - **Together** (the default): every fixture shows the same colour.
  - **Chase:** the colours travel across the rig, set by **Spread**. At 1,
    one whole loop is spread across the line, so with three colours on
    three fixtures each fixture is one colour ahead of the next.
  - **Random:** every fixture runs its own loop through the same colours
    (or palettes): its own shuffled order, its own pace (within ±20% of
    the time per colour) and its own starting point, so the rig drifts and
    fixtures rarely line up. A fixture never gets the same colour twice in
    a row, including from the end of its loop back to the start (unless
    one colour fills more than half the list). The randomness comes from a
    seed saved with the effect, so a restart or a save keeps every
    fixture's loop; **Reshuffle** on the effect's row picks a new seed.

Size does nothing for a colour cycle.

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
- Audio-reactive lighting isn't an effect, but cues can start and stop it
  too: see "Audio react from cues" in [CUE_STACKS.md](CUE_STACKS.md).
- **OSC:** `/effect/<name>` starts it (a 0 stops it, so a TouchOSC toggle
  works) and `/effects/stop` stops them all. The Tools tab shows each
  effect's address.
- **MIDI:** bind a button to **Effect on/off** on the MIDI tab.
- **Agents (MCP):** `list_effects`, `describe_effect`, `create_effect`,
  `update_effect`, `reshuffle_effect`, `start_effect`, `stop_effect`,
  `delete_effect`, `tap_tempo`. **Chat:** "start the front wave".

## Fading in and out

An effect has its own **Fade in** and **Fade out** (seconds, in its editor;
`fade_in_ms` / `fade_out_ms` in the API, `fade_in` / `fade_out` in MCP).
Every start or stop that doesn't give a fade of its own uses them: the
Tools tab's Start, Stop and Stop all, a timeline cue whose fade is left
blank, a cue stack cue, MIDI and OSC. Fade in crossfades from the look into
the effect; fade out crossfades back to the look, and **Stop now** skips
the rest. A fade given by the caller wins, and `0` switches at once.
Stop all with no fade gives each effect its own fade-out. Blackout,
deleting an effect and restoring a show still stop at once.

On a timeline, a start or stop with a blank fade draws the effect's fade,
and its fade box shows that time as a hint.

## API

| Method | Path | |
|---|---|---|
| GET | `/api/effects` | Saved effects, which are running, tap and audio tempo |
| GET | `/api/effects/<id or name>` | One effect, with `running` |
| POST | `/api/effects` | Save one (`name`, `type`, `groups`/`fixtures`, `speed: {mode, bpm}`, `beats`, `size`, `spread`, `order`, `reverse`, `colors`; a colour cycle also takes `palettes`, `hold` and `speed: {mode: "time", seconds}`; `start: true` runs it) |
| PATCH / DELETE | `/api/effects/<id or name>` | Change (a running effect picks it up at once) / delete |
| POST | `/api/effects/<ref>/start`, `/stop` | Start (or restart) / stop one |
| POST | `/api/effects/stop` | Stop them all |
| POST | `/api/effects/tap` | Tap tempo: call on every beat |

A colour cycle:

```json
{"name": "Sea", "type": "color_cycle", "groups": ["back"],
 "colors": ["#0030ff", "#00a0a0", "#00ff40"],
 "speed": {"mode": "time", "seconds": 120}, "hold": 0.5, "mode": "together"}
```

`mode` is `together`, `chase` (uses `spread`) or `random`. A random cycle
gets a `seed` when it's saved; PATCH `{"reshuffle": true}` draws a new one
(or set `seed` yourself, 1 to 2147483647, to bring back a shuffle you liked).

Use `"palettes": ["Deep blue", "Teal", 7]` (names or ids, at least two)
instead of `colors` to take the colours from palettes; they're stored as
ids. `speed.mode` can also be `bpm`, `tap` or `audio`, with `beats` per
colour. A missing palette is refused when saving; a palette cycle that ends
up with fewer than two palettes that set an RGB colour won't start.

Effects are saved in `effects.json` next to the workspace and included in
show snapshots.
