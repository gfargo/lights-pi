# Virtual rig preview

Watch what a timeline's cues would do on a simulated rig, in 2D or 3D, without
sending anything to QLC+ or the lights. Use it to program a show away from the
rig, during rehearsals for example, and to check suggested cues before you
keep them.

## Using it

Open a cue list's timeline (**Cue lists → Edit**) and press **◫ Virtual rig**.
A drawer slides up from the bottom of the screen:

- **2D** is the Stage tab's plan of the room: each fixture's dot takes its
  simulated colour, with a pool of light on the floor where its beam lands.
  Fixtures with an aim on the Stage tab throw their pool that way.
- **3D** is the same room in three.js: fixtures hang at their plan positions
  (3 m up), with a beam cone and a floor pool in their colour. Drag to orbit,
  pinch or scroll to zoom.
- **▶ Play** plays the preview in the browser; the slider scrubs it. Ticks on
  the slider mark each cue: cyan for suggestions, amber for cues the preview
  can't show.
- Clicking or dragging along the timeline's ruler moves the preview to that
  moment, and playing the preview moves the timeline's cursor.
- Next to the clock, the drawer names the cue that fired last (cues fired
  at the same moment are joined with +; suggestions are marked).
- **Tap a fixture**, in 2D or 3D, for its name, colour, level and strobe rate
  at the moment shown; they follow along while it plays. Tap it again, tap
  empty floor, press Esc or ✕ to close the details.
- Strobing fixtures blink at their rate while playing.

### Playing the song along

When the cue list has audio, **▶ Play** plays the song too, in this browser
(never through the Pi), and the preview follows the song's clock so the two
can't drift; scrubbing and the ruler move both. **♪ Song** mutes it (remembered
per browser). Past the end of the song the preview carries on silently to the
last cue. Where the song comes from:

1. The file you attached in the timeline, this page session. The Pi keeps only
   the waveform, so after a reload the drawer offers **♪ Load song…** instead:
   pick the same file (it stays in the browser; nothing is uploaded).
2. A file on the Pi in `~/.qlcplus/audio/` named like the cue list's
   `audio_file`, served by `GET /api/cue_lists/<id>/audio` (byte ranges, so it
   seeks).

On an iPad the song starts from the tap on Play, as iOS requires.
- Snaps and blackouts show as cuts: the browser blends between samples only
  where nothing fired in between, so a cue at 4.05 s doesn't fade in over
  the 100 ms sample step.

While the drawer is open, **Preview on the rig** is switched off, so scrubbing
the timeline doesn't move the real lights. It goes back to how it was when the
drawer closes; tick it again if you want both.

Edits show up within a second, saved or not. Drag the grip at the
top of the drawer to make it taller or shorter. On a phone the drawer sits
above the Blackout button and the tab bar.

### Suggested cues

When the timeline has cues suggested from its audio (**Suggest cues…**, PR
#200), the drawer adds the ones you're keeping (`tl.suggest` entries not
skipped) and shows **+ N suggested** with a box to leave them out. If the
analysis found a tempo, it's sent as `bpm`, so effects set to tap or audio
speed run at the song's tempo.

## How it works

`POST /api/preview/frames` (read-only) simulates the cues on the server and
returns every fixture's colour, level and strobe rate over time. The browser
fetches it once per edit and plays it back locally, so playing and scrubbing
cost the Pi nothing.

- **Same maths as the live actions.** Each cue is turned into the channel
  writes the live action would make, using the same helpers:
  `_color_updates`, `_cct_updates`, `_strobe_updates`, `_brightness_updates`
  (factored out of `apply_color_live` and friends), `scene_to_channel_values`
  for scenes, saved palettes' values, and `_fx_plan` with the pure maths in
  `effects.py` for effects. Colours come from `_live_fixture_colors`, as on
  the Stage tab.
- **Timing follows the cue list runner.** Cues fire in time order; scene and
  palette fades crossfade from wherever the channels are, as `_look_fade`
  does (a new look stops the previous fade where it got to); `fade` cues run
  alongside; a full blackout stops effects and fades; chases step like the
  mock chase runner (a step's own fade and hold, else the chase's).
- **`control-server/preview_sim.py`** is the simulator: pure, no QLC+, no
  Flask, no clock. Tests: `control-server/tests/test_preview_sim.py`, which
  also checks the endpoint never calls anything that writes to the rig.

### Limits

- The simulation starts from a dark rig at 0:00.
- **Generate scene** and **template** cues make their scene with the AI or
  `lightsctl` when they fire, so the preview can't show them; it says so.
- Last writer wins on a channel, as on the mock bus. A QLC+ chase running on
  the real rig may mix with direct channel writes differently.
- Beams are drawn at a fixed 40°; there's no pan, tilt or zoom.
- Cue stacks aren't previewed yet (a GO in the drawer that doesn't go live).

### API

```http
POST /api/preview/frames
{"cues": [...],                 # any cue form; unsaved cues are fine
 "cue_list": 3,                 # or a stored cue list; with "cues", the cues win
 "start_ms": 0, "end_ms": 60000,   # default: 0 to the last cue + 5 s
 "step_ms": 100,                # sample spacing; grows to fit 3000 frames
 "bpm": 124}                    # optional tempo for tap/audio-speed effects
```

Returns `room` (metres), `background` (the plan image's version or null),
`fixtures` (`id`, `name`, `x`, `y`, `z`, `placed`, `rotation`), `start_ms`,
`step_ms`, `frames` (one per sample: `[r, g, b, level, strobe_hz]` per fixture,
or `null` when it's the same as the frame before), `events` (each cue that
fired, with `notes` about anything it couldn't show), `cuts` (times
something changed at once, a cue firing or a chase stepping, so a player
doesn't blend across them) and `cue_errors` (cues that didn't parse; the rest
are still previewed).

## three.js

Vendored in `control-server/static/vendor/three/` (r187, MIT): the ES module
build and `OrbitControls`, with its `import ... from 'three'` pointed at the
local file. The studio's internet is unreliable, so nothing comes from a CDN;
the browser only fetches it the first time 3D is chosen, and caches it after.
`/static/vendor/` is served gzipped (three.js drops from about 2 MB to under
250 KB on the wire; it's compressed once and kept in memory), with an ETag
so a revisit costs a 304. `scripts/vendor_three.sh` refreshes it with `npm pack` from the
workstation. To keep it light on an iPad, the 3D view caps the pixel ratio at
1.5, draws only when something changes, uses no real-time lights per fixture
(beams and pools are additive textured meshes), and gives its WebGL context
back when you switch to 2D or close the drawer.
