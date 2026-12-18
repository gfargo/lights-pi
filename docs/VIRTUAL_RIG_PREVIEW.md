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
  Fixtures with an aim on the Stage tab throw their pool that way. A stage
  edge marked on the Stage tab shows as a dashed line, with the audience
  side shaded (in 3D, a dashed line across the floor).
- **3D** is the same room in three.js: fixtures hang at their plan positions
  (3 m up), with a beam cone and a floor pool in their colour. Drag to orbit,
  pinch or scroll to zoom.
- **▶ Play** (or **Space**) plays the preview in the browser; the slider scrubs it. Ticks on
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

### Keyboard

While the drawer is open, **Space** plays or pauses it from anywhere on the
page (not while typing in a field), whether it was opened from a timeline or
a cue stack. **Esc** closes a fixture's details, then the drawer.

In the timeline, Space plays the virtual rig: with the drawer closed it
opens it and plays from the cursor. Space never starts the cue list on the
rig; if the cue list is already running there, Space pauses and resumes it,
like the **Pause** button. **V** opens or closes the drawer. The timeline's
other shortcuts are listed under it (press **?**) and in the wiki's
[Running a Show](https://github.com/gfargo/lights-pi/wiki/Running-a-Show#keyboard-shortcuts)
page; `static/js/timeline_keys.js` decides which open view a key goes to.

### Playing the song along

When the cue list has a song, **▶ Play** plays it too, in this browser, and
the preview follows the song's clock so the two can't drift; scrubbing and the
ruler move both. **♪ Song** mutes it (remembered per browser). Past the end of
the song the preview carries on silently to the last cue. On an iPad the song
starts from the tap on Play, as iOS requires.

**Songs are saved on the Pi.** Attaching a song in the timeline (**Audio →
Attach…**) draws its waveform in the browser and then uploads the file, so the
virtual rig can play it on any device and after a reload. The status line
shows the upload's progress. Hover the song's name in the timeline to see
whether it's saved on the Pi.

- Stored once, by its content, as `~/.qlcplus/audio/song_<sha256>.<ext>`
  (songs stored before were `cue_list_<id>.song.<ext>`, and still play); the
  cue list keeps the name you attached it under. WAV, MP3, AAC/M4A, FLAC, Ogg
  or WebM, told apart by the file's content. Up to 100 MB
  (`CUE_AUDIO_MAX_MB` in `.env`), and the upload is refused when it would
  leave less than 256 MB free. The same song on two timelines is one file.
- Attaching another song replaces it; removing the audio (✕), renaming it or
  deleting the cue list lets go of it. The file is deleted only once no
  timeline uses it and no saved snapshot recorded it.

**Songs on this device.** **Audio → On device…** lists every song stored on
the Pi: its name, length and size, the timelines that use it, and whether
it is only kept for a snapshot. **Use** gives the open timeline a stored song
without uploading it again (its waveform comes from another timeline using
it, or this browser draws it). The disk line says how much the songs take
and how much the card has left, and **Delete unused** removes the songs
nothing uses. A song a snapshot recorded can be deleted too, after a
warning that restoring that snapshot then can't bring it back.

**The music folder** is a folder on the Pi to copy songs in from, read
only: a USB stick under `/media`, or `~/Music`. Set it under **Music folder
→ Change folder…** (it must be under the service user's home, `/tmp`,
`/media`, `/mnt` or `/srv`), or with `CUE_MUSIC_DIR` in `.env`; on a
desktop install it starts as `~/Music`. Only sub-folders and audio files are
listed, nothing outside the folder can be reached, and a song is copied in
(same checks and size limit as an upload), so the show still works when the
stick is unplugged. Songs copied in stay in the library until you delete
them.
- Songs attached before this was added have only their waveform on the Pi.
  The drawer then shows **♪ Load song…**: pick the file and it's saved on the
  Pi too, so you only do it once.
- A file placed by hand in `~/.qlcplus/audio/` under the cue list's audio name
  is played too.
- An MCP agent attaches a song with `attach_cue_list_audio`: the Pi stores
  the file and computes the waveform itself (non-WAV songs need ffmpeg on
  the Pi). `POST /api/cue_lists/<id>/audio/attach` with `path`, `url` or
  `data_base64` is the route behind it. See
  [MCP_SERVER.md](MCP_SERVER.md#cue-lists-audio-synced-show-programming).
- `lightsctl.sh backup` includes `~/.qlcplus`, so songs are backed up and
  restored with everything else, and backups grow by their size.

**The Pi never plays the song.** It stores the file and sends it to the
browser that asks, and only while a virtual rig drawer is open. The live cue
list runner (**Go**) has no audio in it, so for a show, play the song from the
sound system as usual: nothing changes on the Pi, and keeping a song attached
costs it nothing while the show runs.
- Snaps and blackouts show as cuts: the browser blends between samples only
  where nothing fired in between, so a cue at 4.05 s doesn't fade in over
  the 100 ms sample step.

**From the live look** (in the footer, remembered per browser) starts the
preview from what the rig shows now instead of dark, so a cue list that
assumes a look is already up plays as it would live: a first cue's fade comes
from that look, not from black. The Pi reads the rig's levels for this and
never changes them. They're read again when you tick it, open the drawer or
edit a cue. Effects or chases running on the rig are caught as they are at
that moment, and don't carry on in the preview. If QLC+ can't be read, the
preview starts from dark and the drawer says so.

While the drawer is open, **Preview on the rig** is switched off, so scrubbing
the timeline doesn't move the real lights. It goes back to how it was when the
drawer closes; tick it again if you want both.

Edits show up within a second, saved or not. Drag the grip at the
top of the drawer to make it taller or shorter. On a phone the drawer sits
above the Blackout button and the tab bar.

### Cue stacks

A cue stack's editor has its own **◫ Virtual rig**
button. The drawer opens with **GO**, **Back**, a menu to jump to any cue
and **↺** to start over. Pressing them steps through the stack on the
virtual rig only: nothing goes to QLC+, and the live stack's position
doesn't move.

- A GO works as it does live: effects stop and start on the GO, the fade
  before it stops where it got to, the cue waits its delay, then fades from
  there (fade-out time for channels going down), and a follow time GOes the
  next cue by itself.
- Each GO is pinned to the moment it was pressed. Scrub back and press GO
  again and the GOs after that moment are dropped.
- Next to the clock: the cue it's on, "(follow)" when a follow got there,
  and "(didn't GO)" for a cue with no look (a missing scene, say), which
  doesn't move anything, as live.
- Unsaved edits are previewed; cues are matched by number.

### Suggested cues

When the timeline has cues suggested from its audio (**Suggest cues…**, PR
#200), the drawer adds the ones you're keeping (`tl.suggest` entries not
skipped) and shows **+ N suggested** with a box to leave them out. If the
analysis found a tempo, it's sent as `bpm`, the tempo of each section as
`tempo_map`, and the tracked beats themselves as `beat_map`. Effects set to
tap or audio speed then count whole beats from the beat they start on, so
they pulse on the song's beats, as they follow the mic's beat clock at the
show; an effect whose cycle is whole bars starts on the bar. Before, they
ran at the section's tempo from whenever their cue fired, so their pulses
sat wherever that put them.

A colour cycle's cycle is every colour in turn, as on the rig (the preview
used to run it once per step).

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

- The simulation starts at 0:00, from a dark rig or the live look.
- **Generate scene** and **template** cues make their scene with the AI or
  `lightsctl` when they fire, so the preview can't show them; it says so.
- Last writer wins on a channel, as on the mock bus. A QLC+ chase running on
  the real rig may mix with direct channel writes differently.
- Beams are drawn at a fixed 40°; there's no pan, tilt or zoom.

### API

```http
POST /api/preview/frames
{"cues": [...],                 # any cue form; unsaved cues are fine
 "cue_list": 3,                 # or a stored cue list; with "cues", the cues win
 "start_ms": 0, "end_ms": 60000,   # default: 0 to the last cue + 5 s
 "step_ms": 100,                # sample spacing; grows to fit 3000 frames
 "bpm": 124,                    # optional tempo for tap/audio-speed effects
 "tempo_map": [{"at_ms": 0, "bpm": 132}, {"at_ms": 208500, "bpm": 111}],
                                # optional, wins over bpm for those effects:
                                # the tempo from each time on (at most 64)
 "beat_map": {"beats": [312, 790, ...], "downbeats": [312, ...]},
                                # optional, wins over both: the tracked beats
                                # (ms, at most 20000) and the bars' first beats
 "initial": "live"}             # optional: start from the rig's levels now (read only)
```

For a cue stack, send `stack` (`{"cues": [...]}`, unsaved is fine) or
`cue_stack` (a stored stack's id or name) instead of `cues`, plus the GOs:

```http
POST /api/preview/frames
{"cue_stack": 8,
 "gos": [{"at_ms": 0, "cue": "1"}, {"at_ms": 4000, "cue": 3}]}   # cue: number or id
```

Each GO's event carries `index` (which GO), `cue` (stack index), `via`
(`"go"` or `"follow"`) and `moved`. The reply adds `stack` (`id`,
`number_text`, `label` per cue). GOs that don't parse or name no cue go
to `cue_errors` with `"go": true`.

Returns `room` (metres), `stage_edge` (metres from the back wall, or null),
`background` (the plan image's version or null),
`fixtures` (`id`, `name`, `x`, `y`, `z`, `placed`, `rotation`), `start_ms`,
`step_ms`, `frames` (one per sample: `[r, g, b, level, strobe_hz]` per fixture,
or `null` when it's the same as the frame before), `events` (each cue that
fired, with `notes` about anything it couldn't show), `cuts` (times
something changed at once, a cue firing or a chase stepping, so a player
doesn't blend across them), `cue_errors` (cues that didn't parse; the rest
are still previewed), and `initial` (`"dark"` or `"live"`, what it started
from) with `initial_note` saying why when a live read fell back to dark.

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
