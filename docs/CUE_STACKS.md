# Cue stacks

A cue stack is how most shows run: a numbered list of looks you step through
one at a time with **GO**, as the action happens. Each cue fades in over its
own time. Nothing changes until you press GO.

The **Show** tab has both kinds of show:

- **Cue stacks**, run by hand with GO. Use these for anything that follows
  the performers.
- **Timelines** (called cue lists in the API), run to a clock or a track. A
  timeline plays once from Go by itself, without waiting between cues, and
  holds its last look when it ends. Use one for a part locked to music. See
  [CONTROL_SERVER_ARCHITECTURE.md](CONTROL_SERVER_ARCHITECTURE.md).

## Build one

**Show** tab → **New cue stack**. Give it a name, then tap scenes in the
order the show runs them; each becomes a cue, labelled with the scene's
name. The **Scenes / Palettes / Timelines** switch above the list picks
what you tap: a palette becomes a cue that applies it, and a timeline becomes
a cue that runs it (see [Timelines as cues](#timelines-as-cues)). Set one fade for them all, or leave the fade empty to use each
scene's own fade-in. Reorder the list with the arrows before you create it.
You can also create an empty stack and fill it as below.

- **Record current look**: set the rig how you want it (scenes, the
  Console, the Stage plan, chat) and press it. The cue stores every fixture's
  channels as they are now.
- **Add cues**: the same picker (scenes, palettes or timelines); the cues go at the end.
  A scene is read when the cue fires, so editing the scene later changes the
  cue too.
- **Reorder**: drag a cue by its ⠿ handle, or focus the handle and press the
  up and down arrows. The cues are renumbered 1, 2, 3, and a running stack
  keeps its place on the same cue. **Renumber 1, 2, 3** tidies numbers like
  2.5 without moving anything.
- **From a timeline**: open the timeline and press **Make a cue stack**. Its
  scene and palette cues become stack cues in time order, with their fades;
  effects that start at the same moment ride on the cue. Chases and cues
  with nothing to show are listed as left out. The timeline isn't changed.

### Timelines as cues

A show built from one timeline per song becomes a running order: a cue whose
look is a timeline runs that whole timeline from the top on GO, with its own
timing, effects and attached song. Pick **Timelines** in the New cue stack
dialog and tap them in show order; repeats are fine. **Looks** next to a
timeline adds its scene and palette cues as plain cues instead (as **Make a
cue stack** does), without the timing, effects or song.

- The next GO, **Back** or **Release** stops the running timeline and the
  effects and audio react it started, so one song's lighting doesn't run on
  under the next.
- Such a cue has no fade or delay of its own. **After end s** (its follow
  time) counts from the end of the timeline: its last cue or the end of its
  song, whichever is later. 0 goes straight on to the next cue; empty waits
  for GO. "When a timeline ends, go on to the next cue by itself" in the
  dialog sets 0 on every timeline it adds.
- The timeline's clock is its own: pausing or jumping it on the Timelines tab
  moves the end too. Stopping it by hand cancels the follow.
- Show mode shows the timeline under Now (where it is, which of its cues is
  on), its cues still to come at the top of Next, then the stack's next cues.
- A blackout pauses the timeline; GO (shown as **RESUME**) carries it on from
  there. After a server restart, Resume brings the timeline back paused on
  the same cue, and RESUME carries it on.
- "With music" in the timeline editor follows the run as for any timeline
  run, when that timeline is open there.
- Show mode can play each timeline's song too, in that browser, in step with
  the lights: tick **♪ Music** at the top. It is off until ticked in that
  browser, so a show whose music comes from another device stays silent.
  The browser remembers the tick for 24 hours (or until it is unticked), so
  a reload mid-show keeps the music on. After a reload the browser may need
  a press first: GO, or a tap on "Tap to allow". It plays only a song uploaded to the Pi ("No song on the Pi" otherwise),
  pauses on blackout, and moves to the next song on GO. If the browser
  blocks sound, the box reads "Tap to allow"; tap it.
- Once ♪ Music is ticked, Show mode downloads every song in the stack into
  the browser, one at a time, the current timeline's first. The box counts
  them, with the one on its way ("getting songs 3/10 · 42%"), until it
  reads "all songs here". Downloads are paced, and hold off while a GO is on
  its way or the Pi answers slowly, so they don't crowd out the lights. If
  status answers run late while songs are still arriving, the connection
  box reads "Busy sending songs" (GO still works) instead of "No
  connection"; after 15 seconds of that it reports the connection lost. A song plays
  from its downloaded copy, so a busy Pi or a Wi-Fi drop can't stall it;
  one that isn't downloaded yet streams from the Pi, and moves to the
  download the next time it isn't playing. Tick Music well before the show
  and wait for "all songs here". The browser keeps the downloaded songs
  for 24 hours, so a reload plays them without downloading them again;
  unticking Music deletes them. `showMusicLog()` in the browser console
  lists song changes, downloads (and songs "kept from before"), seeks and
  stalls.
- While ♪ Music is ticked, Show mode draws the running timeline's song as a
  dim waveform standing on the progress bar, the played part in the accent
  colour, with a thin tick at each of the timeline's cues. The next cue gets
  an accent flag with its countdown ("next in 0:48") where it falls in the
  song, so you can see where the loud and quiet passages fall against it.
  It starts at
  the song's "starts at" time and shows for any timeline whose waveform the
  Pi holds. Each song's waveform is fetched once when Music is ticked, never
  on the poll. Turn it off for every Show mode screen under **Settings →
  Show mode**; open Show mode pages follow within about 10 seconds.

Each cue has:

| Field | |
|---|---|
| **Cue** | Its number. Decimals slot a cue in between: 2.5 runs after 2. |
| **Label**, **Note** | What it is, and what to wait for ("on the line *goodnight*"). The note shows next to Now and Next while you run. |
| **Look** | A scene, a palette, the recorded look, or a timeline (runs the whole timeline). |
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
- **Go to** on a row jumps straight to that cue. **Copy** duplicates a cue
  with a number halfway to the next one (2 → 2.5), which is also the quick
  way to insert a cue.
- **Release**: stop any fade or follow and clear the position. The lights
  stay as they are.

The fade runs on the Pi, so closing the browser or losing the iPad's Wi-Fi
mid-fade doesn't stop it. Moving a channel by hand (Console, a scene, MIDI)
during a fade takes that channel out of the fade. **Blackout** stops a fade
and any follow.

One stack is active at a time: the one that last got GO, Back or a jump.

## Effects from cues

A cue can start and stop effects ([EFFECTS.md](EFFECTS.md)) when it's
fired, through the API or MCP: `"effects_start": ["Front wave"]`,
`"effects_stop": ["Rainbow"]`, or `"effects_stop": "all"`. Stops happen
first, so one cue can swap one effect for another.

## Audio react from cues

A cue can also start or stop audio-reactive lighting
([AUDIO_REACTIVE.md](AUDIO_REACTIVE.md)). In the cue editor, pick it under
**Audio react**: flash on every hit, on the kick or on the snare, flash and
vibrate (a 600 ms shimmering fade) on every hit or on the kick, colour
following loudness, or the spectrum. Through the API or MCP the cue takes
the same settings as `enable_audio_react`:

```json
"audio_react": {"effect": "flash", "react_to": "kick", "decay_ms": 150, "groups": ["Pars"]}
```

and `"audio_react_stop": true` stops it. For hits that shimmer out, add
`"decay_style": "vibrate"` (optionally `"vibrate_hz"` and `"strobe": true`):

```json
"audio_react": {"effect": "flash", "react_to": "kick", "decay_ms": 600, "decay_style": "vibrate"}
```

A cue that sets groups, bands, strobe or its own decay or rate shows as one
entry in the editor and keeps them. The virtual rig preview can't hear the
mic, so it notes that the cue vibrates on hits instead of drawing it.

- The microphone turns on if it's off, with the last device and sensitivity.
- The cue's look fades in underneath: the flash falls back to it, and
  amplitude and spectrum draw over it.
- Stopping puts back the look from before audio react started; the cue's
  own look then fades in over it.
- Starting audio react while another audio react effect runs replaces it.

## Palettes

A palette is a named preset for one part of a look: **colour**, **intensity**
or the **full look**, on all fixtures, a group, or chosen fixtures. Make
one under **Palettes** on the Show tab: set the lights, pick the kind
and the fixtures, and press **Save current look**. Colour keeps only the
colour channels (red, green, blue, white, warm, cool, amber…); intensity
keeps the dimmer (or the colour channels on fixtures that have no dimmer).

A cue's **Look** can be a palette instead of a scene. The cue stores which
palette, not its levels, and reads them when it's fired, so changing
"Warm wash" once (**Update** captures the rig again) changes every cue that
uses it on its next GO. Renaming a palette keeps its cues. Each palette
lists the cues that use it, and deleting one that's in use asks first.

Through the API or MCP a cue can layer several palettes, later ones winning
on a shared channel: `{"number": 4, "palettes": ["Warm wash", "Half front"]}`.

QLC+ scenes store their own levels, so a scene can't follow a palette; use
a palette cue, or **Apply** the palette and save a scene from it.

## Show mode

Open **Show mode** (on the Show tab, or `/show`) on the iPad for the
performance. It runs a cue stack, or a timed cue list (below). It's a separate page with nothing on it that edits anything:

- Pick the stack once; the page remembers it. Hold **change stack** to pick
  another, and hold **exit** (1.5 s) to go back to the full app.
- Current and next cue with their notes in large type, the fade's progress,
  a big **GO**, **Back** and **Blackout**.
- While a stack cue's timeline runs, its note shows under Now until a
  timeline cue with a note of its own fires; from then on Now shows the
  latest timeline note ("fade out the music…"). So the stack cue's note can
  say what to wait for before GO, and the timeline's notes say what happens
  during the scene.
- After a Blackout a red banner stays up until a GO, or until you hold
  **restore** (1 s), which fades back to the current cue's look.
- If the Pi stops answering for 2 s, a red banner says so and GO, Back and
  Blackout are switched off, so a press can't silently do nothing. A green
  "Reconnected" shows when it's back.
- GO from MIDI, OSC or an agent shows up on the screen within half a second.
- Bluetooth page-turner pedals and keyboards work: Space, Enter, Page Down or
  → for GO; Page Up or ← for Back. Presses closer than half a second apart
  count as one.
- The screen is kept on with the Screen Wake Lock API where the browser
  allows it (it needs HTTPS), and otherwise with a silent looping video. For
  a long show, also set the iPad's **Auto-Lock** to Never, or use Guided
  Access to stop anyone leaving the page.
- The silent video only helps on an iPad or phone. On a laptop at a plain
  `http://` address the display can still sleep, and the chip says
  **Screen may sleep**. Open show mode at its `https://` address
  ([TAILSCALE.md](TAILSCALE.md): the control server is on `:5443`); when the
  server answers there, show mode offers **Hold for HTTPS**. No browser
  keeps the screen on for a tab that isn't the one in front.

**After a restart.** The server saves where the show is (the cue stack's
cue, Blackout, running effects, cue lists and their position) about once a
second. If it restarts mid-show (a crash, a deploy, or the Pi rebooting
after a brown-out):

- the cue stack is back on its cue by itself, so the next GO is the right
  one;
- effects and cue lists that were running wait for you: show mode and the
  main app show what was running, with **Hold to resume** (show mode) or
  **Resume**, and **Dismiss**. Cue lists come back paused where they were
  (to within 5 s), so you choose when they carry on;
- if the show was in Blackout, it stays dark after a reboot instead of the
  last look coming back up.

Anything saved more than four hours earlier counts as a different day and
isn't offered. `SHOW_RESUME=0` turns all of this off.

**Timed cue lists in show mode.** Pick a cue list instead of a stack and
the big button becomes **GO** (start from the top), **PAUSE** or **RESUME**.
Now and Next show the last and coming cue with a countdown, the bar shows
the time through the list, and **Hold to stop** stops it.

Tip: add `/show` to the iPad's home screen for a full-screen app with no
Safari toolbar.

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
| GET/POST | `/api/palettes` | List palettes (with the cues using each) / create one (`name`, `kind`, `groups`, `fixtures`; captures the live output unless `values` is given) |
| GET/PATCH/DELETE | `/api/palettes/<id or name>` | Describe / rename or replace values / delete (`?force=1` when cues use it) |
| POST | `/api/palettes/<ref>/record` | Re-capture its levels from the live output |
| POST | `/api/palettes/<ref>/apply` | Put its levels on the rig now |
| GET | `/api/cue_stacks/active` | Current and next cue, running fade (`duration_ms`, `elapsed_ms`), `following`, `blackout` (a full blackout since the last GO or any light coming back), `fired` (cues fired since the server started), and `timeline`: the timeline the current cue runs, with `elapsed_ms`, `duration_ms`, `paused`, `ended`, `stopped` |
| POST | `/api/cue_stacks` | Create: `{"name", "description", "cues": [...]}` |
| GET | `/api/cue_lists/<id or name>/stack_cues` | A timeline's scene and palette cues as stack cues, without making a stack (the dialog's **Looks**); returns `cues` and `left_out` |
| POST | `/api/cue_lists/<id or name>/to_cue_stack` | Make a new stack from a timeline's scene and palette cues, in time order. Optional `{"name"}`; returns the stack and `left_out`, the cues it couldn't take |
| GET / PATCH / DELETE | `/api/cue_stacks/<id or name>` | Describe, change (name, description, the whole `cues` array), delete |
| POST | `/api/cue_stacks/<id>/record` | Add a cue from the current output: `{"number", "label", "note", "fade", "groups"}`, all optional; an existing number gets its look replaced |
| POST | `/api/cue_stacks/<id>/go` | GO; `{"cue": 12}` jumps to a cue by number or id |
| POST | `/api/cue_stacks/<id>/back` | Back |
| POST | `/api/cue_stacks/<id>/release` | Release |

A cue in the API: `{"number": 2.5, "label": "", "note": "", "look": {"scene_id": "16"}`
or `{"values": {"1": 255}}`, `"fade_ms": 3000, "fade_out_ms": null,
"delay_ms": 0, "follow_ms": null}`. Times can also be given as `"fade": "3s"`.
Cue ids are kept when you renumber, so the running position follows the cue.

A cue may also have `"ext"`: data belonging to installed
[extensions](EXTENSIONS.md#cue-data-and-cue-fields), keyed by extension name,
such as `{"hello": {"name": "Sam"}}`. The server keeps it as sent and never
reads it. It is limited to 4 KB of JSON a cue, nested at most 6 deep. A
`PATCH` that sends a cue without `ext` keeps what that cue had; `"ext": {}`
clears it. Data of an extension that isn't installed is kept too.
Stacks are stored in `cue_stacks.json` next to the workspace.
