# Audio reactivity

A USB microphone on the Pi lets the rig follow the music. It detects the
tempo (BPM), individual hits (and whether each is a kick or a snare) and how
loud it is, then flashes the fixtures on hits, shifts their colour with the
loudness, or steps a chase in time with the beat. Everything runs on the Pi;
no audio leaves it.

## What you need

- **A USB microphone that needs no driver** (USB audio class compliant).
  Almost any cheap USB lavalier, desk or "conference" mic works, as does a
  USB audio interface with a mic or line input. A line feed from the mixing
  desk gives the steadiest tempo; a room mic picks up talking and footsteps.
- **The audio packages.** `scripts/provisioning/setup.sh` installs
  PortAudio, and `control-server/requirements.txt` pulls in `sounddevice`
  and `numpy`. On an install that predates them, run
  `bash scripts/deploy.sh`, which installs new Python dependencies.

## Set it up

1. Plug the mic into the Pi. On a Pi 3 use a short cable or plug it in
   directly; a mic on a long hub can add to the Pi's power problems.
2. Check the Pi sees it:

   ```bash
   ./lightsctl.sh ssh
   arecord -l          # the mic should be listed as a capture device
   ```

   If it is not listed, try another port or another mic; nothing in Lights
   Pi can fix a mic the kernel does not see.
3. Check the control server is ready:

   ```bash
   curl -s http://<pi-host>:5000/api/audio
   ```

   `"available": true` means the audio libraries loaded. `false` means the
   packages above are missing.

The engine listens to the system's default capture device. With more than
one input attached, pass the one you want when enabling it through the API
(`"device": "hw:1,0"`, the card and device numbers `arecord -l` prints).

## Use it

Open **Audio** in the control UI (under More on a phone).

1. **Enable mic.** The BPM readout, the hit bar (with the kind of the last
   hit) and the loudness meter come alive.
2. **Calibrate** while the room is at its normal background level, before the
   music starts. It measures the background noise and sets the noise gate to
   three times that level, so talking and air-conditioning hum stop
   triggering hits. Or set the gate by hand with **Sensitivity**: lower
   reacts to quieter sounds, higher ignores more. Moving the slider while
   the mic is on takes effect straight away.
3. Choose what the lights do under **Effect**, then **Apply** (you can
   switch effects while the mic is on):
   - **Flash** takes every fixture's brightness to full on each hit
     and fades it back to the look underneath. **When** is *On each hit the
     mic hears* (a little after the sound), or *On the beat*: it flashes on
     the beat the mic is following, ahead by the beat offset, so the flash
     lands with the beat. Until the mic has the beat it flashes on hits.
     **React to** picks the hits (on each hit only):
     any, kick drum only, or snare (which also catches claps and hats).
     **Fade back** sets how long the fade takes; short suits fast music,
     long suits slow. If you change scene while it runs, the flash fades
     back to the new scene. **Fade style** *Vibrate* makes each hit shimmer
     out instead of fading evenly: the brightness flickers fast on the way
     down, starting deep and shrinking with the fade, so the light settles
     onto the look underneath without a step. A harder hit vibrates longer
     and deeper (the hit's loudness, relative to the room, sets both). Use a
     longer fade (~600 ms) so the shimmer has time to show. **Vibrate rate**
     sets the flicker, 4–15 Hz. With **Use the strobe channel**, fixtures
     that have one (such as the SlimPAR Pro W, channel 6) strobe through the
     first 40% of the fade and then flicker with their dimmer; the others
     flicker with their dimmer all the way.
   - **Colour follows loudness** sets the colour fixtures from deep blue
     when quiet, through violet and red, to amber when loud, getting
     brighter as it goes. Warm/cool white fixtures follow the loudness with
     their brightness. The loudness adjusts itself to the room, so a quiet
     set and a loud one both use the whole range.
   - **Bands to fixtures** gives each fixture one frequency band: bass
     (red), mids (amber) or highs (blue), like a spectrum analyser. Colour
     fixtures show the band's colour, white fixtures its brightness, and a
     quiet band glows faintly rather than going dark. The fixtures are split
     into thirds from left to right across the **Stage** plan, so place
     them there first; if any fixture isn't on the plan they're split in
     fixture order. Three meters under the effect show each band and how
     many fixtures follow it. Each band adjusts its own range, so a
     bass-heavy mix still moves the highs. To choose the fixtures per band
     yourself, use the API's `bands` (below).
   - **Off** keeps the mic listening (for audio-tempo chases) without
     touching the lights.

   Disable puts back the look from before the effect started.
4. **Audio-tempo chase** picks one of your chases and steps it at the
   detected BPM instead of its own fixed speed. **Stop** returns it to
   normal.

Detected tempo is kept between 60 and 200 BPM. The Pi follows where the
beats fall as well as how fast they come, so effects set to audio speed
and audio-tempo chases pulse on the music's beats rather than from
whenever they started. It takes a few seconds to lock on after the music
starts or changes tempo, and through a quiet passage it carries on at the
last tempo.

### Colour steps

**Colour steps** changes colour lights to the next colour in a set, on
the music. **Change colour** sets when:

- **On every beat**, **Every bar (4 beats)** or **Every phrase (4 bars)**:
  on the beat the mic is following, timed with the beat offset like Flash
  on the beat. Until the mic has the beat, it changes on hits instead
  (every 4th hit for bars, every 16th for phrases).
- **On each kick**, **On each snare or clap** or **On every hit**: when the
  mic hears one.

**Colours** picks a set: Rainbow, Warm, Cool, Club or Fire. Through the API
you can give your own list of 2–16 colours. **Fade** is a cut by default,
or a fade of up to 1 s (2 s through the API). **Spread the colours across
the lights** gives each light the next colour along from the last, so the
colours move across the rig; without it, every light changes together.
Lights without colour channels stay as they are.

Bars and phrases count from the beat that is the one (see Bars and
phrases).

### Colour from the sound

**Colour from the sound** gives colour lights a colour from how the music
sounds: deep red for bass-heavy music, through orange and amber, to light
blue and blue for bright, trebly music. It measures the balance of the
whole spectrum (its spectral centroid), smoothed over about 3 seconds, so
the colour drifts with the song rather than jumping with each drum hit. It
holds its colour through quiet.

The Audio tab shows where the music sits now. Most songs measured on the
studio's show sit between warm and bright. **Warmth** shifts the whole
range warmer or cooler, for a room or a set that sits at one end. Lights
without colour channels stay as they are.

### When the music stops

Each effect has a **When the music stops** setting. Left on **Keep
reacting**, the effect carries on through silence, as it always has: a
flash rests on the look underneath, but colour-follows-loudness and bands
to fixtures drop to their quiet colours. The other choices take over after
a few seconds of quiet (**After**, 1–30 s on the Audio tab, 4 s by
default), with nothing getting past the noise gate:

- **Rest on the look underneath**: the effect's lights fade to the look
  from before the effect started, or to a scene applied since.
- **Go dark**: they fade out.
- **A scene**: they fade to that scene's values. Only the lights the effect
  drives change; a scene's other channels are left alone.

The fade to the quiet look takes 1.5 s. As soon as sound has been past the
gate for a quarter of a second, the effect comes back within a quarter of a
second, so the first beat of the next song lands. The effect's status line
says **resting (quiet)** while it's on the quiet look. Turning the mic off
counts as quiet.

### Which beat

In some songs the strongest hit isn't the one you'd call the beat: a bass
note two-thirds of the way through each beat, a clap on the off-beat. The
mic follows the strongest, so the pulses can sit on the wrong hit. The
**Which beat** panel fixes that:

- **Tap the beat** 4 times or more, evenly, on the hit you want. The
  lights move there and stay. If your taps' tempo is the one the mic
  hears, the mic keeps the tempo and your taps only set where the beat
  falls. If it isn't (the mic heard half or another tempo), your tempo
  wins. A tap more than 2 seconds after the last starts a new count.
- **The taps let go when the song changes:** after 2 seconds of silence,
  or when the mic hears another tempo for 2 seconds. **Find the beat
  again** lets go straight away.
- **Lock to track** holds the tempo once it has been steady for about 8
  seconds and lets the beat move only gently, so a fill or a busy chorus
  can't pull it about. It finds the beat again on its own when the song
  changes. It's saved with the mic settings. On the 12 songs it was
  measured against it made the pulses steadier, but not more often on
  the beat, so it starts off.
- The state shows on the panel: **Listening**, **Following the mic**,
  **Locked**, **On your taps** or **Finding the beat**.
- The taps reach the Pi a few milliseconds after you make them, over the
  network. The beat offset takes up any steady difference.

### Bars and phrases

Colour steps can change every bar (4 beats) or every phrase (4 bars), so it
matters which beat is the one. The **Which beat** panel shows where the
beat is now ("Beat 3 of 4 · bar 2 of 4") and where the count comes from:

- **From your mark**: press **Mark the one** on the first beat of a bar.
  The beat nearest the press becomes the one, until the song changes.
- **Heard from the kicks**: kicks that land on the beat add weight to their
  beat of the bar, snares (the backbeat) take a little away, and old hits
  fade. It names a beat only once one clearly leads, as with an accented
  kick on the one; with a kick on every beat (four on the floor) it doesn't
  guess.
- **Counting from when the beat started**: neither of the above, so bars
  are counted from the first beat the mic followed.

A new song forgets the one: a re-sync, or 2 seconds of quiet. Phrases are
always 4 bars of 4 beats.

### Beat offset

The lights always change a little after the sound: the sound has to reach
the mic, the sound card buffers it, and on the way out there's the frame,
QLC+, the DMX adapter, wireless DMX and the fixture itself. So effects on
audio speed don't wait for the beat. They run on the beat clock, a little
ahead of it, so the light lands with the sound.

- **The sound card's delay is measured.** When the mic starts, the server
  reads how long the sound card holds each buffer and stamps the beats
  that much earlier. The **Beat offset** panel shows the figure.
- **The rest is the beat offset**, 50 ms to start with. Set it by eye:
  play a track with a clear kick, start a **Dimmer pulse** on audio speed
  and 1 beat (pick it under **Check it by eye**), and move the slider until
  the pulses land on the kick. Raise it if the lights are late. The ±5
  buttons step it, and the lights follow while you drag.
- It's saved with the mic settings (`~/.qlcplus/audio.json`) and
  survives a restart. `AUDIO_BEAT_LEAD_MS` in `.env` only sets the default
  that **Back to default** returns to.
- It moves effects and chases that follow the mic's beat, including the
  shared tempo when the mic drives it, and the flash when **When** is *On
  the beat*. A flash on each hit can't be moved earlier: it fires when the
  hit is heard.

### What sets the tempo

Normally an effect on audio tempo follows the mic and one on tap tempo
follows your taps. **What sets the tempo**, at the top of the Audio tab, can
give all of them, and audio-tempo chases, one tempo instead. It's a list in
order of preference: **MIDI clock** ([MIDI.md](MIDI.md#midi-clock)), the
**mic**, **tap tempo** and a **fixed BPM**. The first one that is there
drives; the list marks it and shows its BPM, with a dot that blinks on the
beat.

- Move sources up and down, or take them out with ✕.
- When the one driving drops out for 1.5 seconds the next takes over, and
  the page says which and when. When it comes back for 2 seconds it takes
  over again. If nothing else is there, the last tempo carries on.
- Nothing changes until you pick a MIDI port, change the order or press
  **Use one tempo for everything**. **Back to each effect's own tempo**
  undoes it.
- Effects on a set BPM or on seconds keep their own speed, and so do tap
  chases.
- The choice is kept in `~/.qlcplus/tempo.json`. It belongs to the machine,
  so a show snapshot doesn't carry it.

### From cues

Cue stack cues and timeline cues can start and stop audio react, so a song
section can flash on the kick and the next one go still. See "Audio react
from cues" in [CUE_STACKS.md](CUE_STACKS.md).

## How it decides

- **Kick or snare.** At each hit the Pi looks at the last ~46 ms of sound.
  Mostly below 150 Hz is a kick; a large share above 2 kHz with little low
  end is a snare (claps and hi-hats land here too); anything else, such as
  a vocal or a chord, counts only for *Any hit*. A bass-heavy room mic can
  make snares read as kicks; a line feed tells them apart best.
- **Latency.** Effects render about 33 times a second on the same thread
  that talks to QLC+, so a hit reaches the lights within one frame (~30 ms)
  plus QLC+'s own output time.
- **Beat phase.** Every quarter second the Pi looks at the last 6 s of
  onsets (the onset curve from `onset_detect.py` plus the bass band's, so
  the kick counts double and hi-hats on the off-beat don't pull it over):
  the tempo from
  how the onsets repeat, leaning towards ~120 BPM and towards the tempo it
  already has, then where the beats fall. A phase-locked loop
  (`beat_clock.py`) follows those estimates and gives a beat position that
  runs smoothly: each correction is spread over the next beat. If it sits
  on the off-beat for a few seconds it moves over by half a beat. Effects
  on audio speed and audio-tempo chases count from that position, rendered
  the beat offset ahead to make up for the time from the music to the
  lights ([Beat offset](#beat-offset)). Each hop is stamped when it was
  heard: the time the read returned less the sound card's reported input
  latency. Tap tempo works the same way: the
  last tap is a beat. The BPM readout shows the beat clock's tempo while it
  is locked.
- **Beat phase is not yet heard on a real mic.** It was measured by
  replaying a show's eleven tracks through the same capture code on a
  workstation (pulses within a tenth of a beat of the beats: 50% of the
  time, against 20% before, which is chance). The 50 ms default offset is
  an estimate until it's set by eye on the rig; see #226.
- **Vibrate rate.** At ~33 frames a second the lights can only show a
  flicker up to about 16 Hz; anything faster would fold back into a slow
  wobble. So the rate is capped at 15 Hz, and each dip's depth is varied a
  little per frame so it reads as a shimmer rather than a clean wave. The
  strobe channel isn't bound by that: the fixture strobes on its own.
- **Hit strength.** Each hit carries the auto-gained loudness at the moment
  it fired (0–1). Only the vibrate style uses it: a full-strength hit
  vibrates for the whole fade and dips by up to 85%, a soft one for half
  the fade and by up to 35%.
- **Not yet heard on a real mic.** The vibrate style is tested against its
  maths and the frames it writes, not yet by ear (see #226).
- **Bands.** Low is 30–150 Hz (kick, bass), mid 150 Hz–2 kHz (vocals,
  guitars, keys), high 2–8 kHz (snare crack, hats, cymbals): the same split
  that tells kicks from snares, measured about 43 times a second.

## API

For agents, the MCP server has `get_audio_state`, `enable_audio_react`,
`disable_audio_react` and `set_audio_sensitivity` (see
[MCP_SERVER.md](MCP_SERVER.md)). Scripts can call the endpoints directly:

| Method | Path | Body |
|---|---|---|
| `GET` | `/api/audio` | Current state: `available`, `enabled`, `bpm`, `level` (0–1), `bands` (low/mid/high, 0–1), `beat` (`locked`, `confidence` 0–1), `last_onset_kind`, `sensitivity`, `device`, `beat_offset_ms`, `beat_offset_default_ms`, `input_latency_ms`, and `react` (the running effect, or null; for spectrum it includes `fixtures_per_band`) |
| `POST` | `/api/audio/enable` | All optional: `effect` (`"flash"`, `"amplitude"`, `"spectrum"`, `"steps"`, `"tone"`, an installed extension's `"<extension>.<id>"` with its `options`, or null), `react_to` (`"any"`, `"kick"`, `"snare"`), `decay_ms` (50–2000, default 250), `groups`, `bands` (spectrum: `{"low": ["back"], "mid": ["front"], "high": [3, 4]}`, group names or fixture IDs; fixtures not named sit out; omit to split automatically), `decay_style` (flash: `"smooth"`, the default, or `"vibrate"`), `vibrate_hz` (vibrate: 4–15, default 12), `strobe` (vibrate: `true` drives strobe channels for the first part of the fade), `timing` (flash: `"hit"`, the default, or `"beat"`: on the mic's beat, with the beat offset, falling back to hits until it has one), `warmth` (tone: -0.5 cooler to 0.5 warmer, default 0), `step_on` (steps: `"beat"`, the default, `"bar"`, `"phrase"`, `"kick"`, `"snare"` or `"hit"`), `colors` (steps: `"rainbow"`, the default, `"warm"`, `"cool"`, `"club"`, `"fire"`, or a list of 2–16 `"#rrggbb"`), `spread` (steps: `true` puts each light one colour along), `step_fade_ms` (steps: 0, a cut, to 2000), `quiet` (`{"look": "base" \| "dark" \| <scene name or ID>, "after_s": 4, "fade_ms": 1500}`: what the effect's lights fade to after `after_s` of quiet, 1–60; `fade_ms` 0–10000; omit to keep reacting), `device`, `sensitivity`. Calling it again changes the effect without restarting the mic. `react_to` alone means `flash` |
| `POST` | `/api/audio/disable` | Stops the effect (restoring the look underneath) and capture |
| `POST` | `/api/audio/sensitivity` | `{"sensitivity": 0.02}`; changes the gate without restarting |
| `POST` | `/api/audio/beat` | One of `{"lock": true}` (lock to track on, `false` off; saved), `{"resync": true}` (find the beat again) `{"ago_ms": [1500, 1000, 500, 0]}` (put the beat on taps, each that many ms before the request; 4 or more, evenly spaced) or `{"one_ago_ms": 0}` (the beat nearest that many ms before the request, 0–5000, is the one: bars count from it until the song changes). 409 while the mic is off (and, for the one, while it has no beat). The `audio_level` event carries `bar`: `{"beat": 1–4, "bar": 1–4, "source": "marked" | "heard" | null}`. `GET /api/audio` returns `lock_to_track`, and `beat.state` (`off`, `listening`, `following`, `locked`, `resyncing`) and `beat.held` |
| `POST` | `/api/audio/beat-offset` | `{"ms": 80}` (−200 to 400), or `{"reset": true}` for the default. Takes effect on the next frame and is saved. `GET /api/audio` returns it as `beat_offset_ms`, with `beat_offset_default_ms` and `input_latency_ms` (the sound card's, while capturing) |
| `POST` | `/api/audio/calibrate` | Needs the engine enabled; returns the measured noise floor and new threshold |
| `POST` | `/api/audio/chase/<id>/start` | Steps chase `<id>` at the detected BPM |
| `POST` | `/api/audio/chase/<id>/stop` | Returns the chase to its own speed |
| `GET` | `/api/audio/chases` | Chases currently following the audio |
| `GET` / `POST` | `/api/tempo` | What sets the shared tempo: `order`, `sources`, `source` (the one driving), `bpm`, `last_beat_ms`, `last_change`, `midi`. POST any of `order` (`["midi_clock", "audio", "tap", "fixed"]`, or null for each effect's own tempo), `midi_port` and `fixed_bpm` |

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `available: false` | numpy, sounddevice or PortAudio missing; redeploy or rerun provisioning |
| Enable fails, or BPM stays at 0 | No capture device (`arecord -l` is empty), or the gate is above the music; lower **Sensitivity** |
| The mic was plugged back in but capture hasn't started | On a Pi (Linux) it starts within about 5 s of the card appearing. Off Linux the server looks for the mic less often the longer it's gone, down to once a minute, so it can take that long; press **Enable** to start it now |
| Lights flash on talking or footsteps | Gate too low; **Calibrate** in a quiet moment, or raise **Sensitivity** |
| *Kick* never fires, or every hit is a kick | Room mic hearing mostly bass or mostly treble; try *Any hit*, or move the mic |
| Colour stays blue | Loudness meter near 0: the gate is above the music; lower **Sensitivity** |
| Tempo wanders or doubles | Room mic hearing too much; move it toward the speakers or use a line feed |
| Pulses land just before or after the beat, every time | The time from the music to the lights differs from the beat offset; move **Beat offset** on the Audio tab (higher if the lights are late) while a pulse runs |
