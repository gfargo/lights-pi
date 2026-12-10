# Suggest cues from the audio

A timeline (cue list) with its audio attached can propose cues from the
track: changes on drops, slow builds where it climbs, pull-backs where it
falls quiet, section changes where the sound itself changes (strings coming
in, the music switching), and hits on the kick, the snare and the hats. Each kind of
moment can fire several things at once: a scene, an intensity bump, a strobe
of the current look, an effect on top. The analysis runs in your browser.
Nothing goes to the rig and nothing is saved until you add the cues and press
**Save**.

## Using it

1. Open a timeline and **Attach…** its audio. (A timeline that already has a
   waveform works too; see [What it hears](#what-it-hears).)
2. Press **Suggest cues…** in the toolbar. The dialog shows the length, the
   tempo of each section (≈ 132 → 111 → 103 BPM; hover for each section's
   times and confidence), the drops, builds, pull-backs and changes it
   found, how many onsets there are in the low, mid and high bands, and the
   fade at the end if there is one (that one is not suggested).
3. Give each kind of moment one or more **layers**. They fire together, in
   order, at that moment:

   | Moment | What it is |
   |---|---|
   | **Drops** | A sudden jump in loudness: a chorus or drop landing. Also the classic dance drop at the end of a build, where the kick and bass land as the riser stops, even when the riser was as loud overall. The hover says which band jumped most (a bass drop, say) and what else changed. |
   | **Pull-backs** | A sudden or steady fall: a breakdown, a verse. The fade at the very end is left out. |
   | **Builds** | Loudness climbing for 4 s or more, a riser in the highs over a steady level, or the sound brightening by an octave or more at a steady level (a sweep: a filter opening, a line climbing), up to the next drop. |
   | **Changes** | A new section where the loudness may hardly move: the spectrum's shape, its brightness or how busy it is changes. The hover says what changed: *brighter*, *darker*, *bass in*, *highs out*, *busier*, *calmer*, *louder*, *quieter*. |
   | **Hits** | The strongest onsets across the whole spectrum, moved onto the beat when within 70 ms. |
   | **Kick / bass** | Onsets in the lows (30–150 Hz), moved onto the beat. |
   | **Snare / mids** | Onsets in the mids (150 Hz–2 kHz): snares, claps, stabs, vocal entries. |
   | **Hats / highs** | Onsets in the highs (2–8 kHz): hi-hats, cymbals, shakers. |
   | **Beats** | The tracked beat in the louder parts, at the level you pick: every beat, the 1 and 3 of each bar, each bar, every 2 bars, or each phrase (4 bars). |

   Hits and the three bands have **How many**: Few (the biggest, 4 s apart),
   Some (2 s), Many (1 s) or Nearly all (¼ s). Changes have **How many**
   too: Few (only the clearest, at most one every 80 s on average), Some
   (one every 40 s) or Many (one every 20 s); within that the strongest win.

   Drops and changes have **Land**: *On the hit* (the default), or *Where
   it cuts out before*. Songs in a show often switch with a breath of
   near-silence before the next one lands, and a cue usually belongs where
   the old one stops. A drop or change with a short dip (up to 6 s, at
   least 8 dB under the level before it and coming back up as far) then
   lands where the dip starts; one without stays on its hit. The count in
   brackets says how many have a dip, and the hover gives both times.

   | Layer | What it adds | On a build |
   |---|---|---|
   | **Scene** | Change to a scene, with a fade | Fades across the whole build |
   | **Palette** | Apply a palette, with a fade | Fades across the whole build |
   | **Intensity** | Fade the brightness of the current look to a level; optionally back to another level after a moment (a bump) | Rises across the whole build |
   | **Strobe** | Strobe the current look at a rate, then stop after a length | Strobes until the build ends |
   | **Effect** | Start an effect on top of the look (rainbow, pulse, wave); stop it after a time, or keep it running | Runs for the build |
   | **Stop effect** | Stop one effect, or all | |
   | **Blackout** | Blackout | |

   Some combinations:

   - **Drop:** scene *Full* + effect *Rainbow* + strobe 15 Hz for 400 ms.
   - **Build:** scene *Warm* (fades in over the build) + intensity to 100%.
   - **Kick:** intensity to 100% then back to 70% after 200 ms (a pump on
     every kick, under whatever scene is up).
   - **Hats:** a palette, or a short strobe at 20 Hz.

   The mapping is remembered in this browser. A layer whose scene, palette
   or effect isn't picked yet is marked amber and adds nothing.
4. **Show on the timeline.** The suggestions appear in a cyan dashed lane
   under the cues: builds on the top row, single moments below, each with a
   dashed line up to where it lands. Hover one to see what it adds. Click one
   to skip it (or keep it again); the chips in the bar below skip or keep a
   whole kind at once.
5. **Add N cues** (or **Add N moments (M cues)** when a moment adds more
   than one cue) puts the kept ones on the timeline, selected, so you can
   move or delete them like any other cue. **Discard** drops them all.
   **Change…** goes back to the mapping.
6. **Save.**

When moments land together the bigger one wins: nothing else lands within
½ s of a drop, pull-back or change, a change within 3 s of a drop, pull-back
or build is that moment already, and beat cues give way to any hit.

A choppy passage (the music cutting in and out every few seconds) would
otherwise give a run of drops and pull-backs. Three or more within 15 s of
each other become one, the biggest, and its hover says how many it stands
for and over what span. Builds that overlap keep the bigger climb, and a
build that picks up again within 3 s of the last (with no drop between)
continues it.

## Snap to the music

Cue sheets give rough times ("about 11:25, the clouds come in"). Type the
rough time into a cue's **Time** and press **Snap to the music**, or put the
cursor near the moment and press **Find the change near the cursor** (then
**+ Cue at cursor**). Either moves to the strongest drop, pull-back, change,
build start or peak, or the start of a dip just before a drop or change,
within 6 s, weighed by its size and by how far it is, and the status line
says what it found. With nothing like that nearby it
takes the biggest smaller bump in the sound, then the strongest hit within
1.5 s. It uses the same analysis as Suggest cues, so it works from the
stored waveform too (coarser, loudness only).

## Section info: tempo and details for a stretch of the song

To time cues by hand against one passage, select it and ask what's in it.
Shift-drag across the ruler or waveform, or press **⟷ Section info** in the
toolbar and then drag (the way to do it on a phone or tablet). A tap clears
the section, and so does Esc. Press **Get info** in the panel under it:

- **Tempo**: BPM to a tenth, how sure it is (steady beat, probably, unsure),
  the beat and bar lengths (4/4 assumed), and the half- and double-time
  readings, in bold when the beat grid backs them.
- **Beats**: how many beats and bars, whether the bar lines are clear or a
  guess, and the first downbeat (click it to move the cursor there). The
  waveform shows the downbeats as full-height lines and the beats as ticks.
- **Loudness**: average and peak level (dBFS), the range, whether it builds,
  falls away, swells or dips, a small curve of it, and how much of the
  whole song is quieter.
- **Mix**: the share of bass (30–150 Hz), mids and treble (2–8 kHz).
- **Key**: from the notes' pitch classes, matched against the
  Krumhansl–Kessler key profiles, with its relative major or minor (the two
  share notes and often come out close).
- **Put a cue on every** beat, 1 and 3, bar, 2 bars or 4 bars: with one cue
  selected it adds copies of it, otherwise new scene cues to fill in. One
  undo step.

It all runs in this browser, in a Web Worker: the song is fetched from the
Pi (or the file picked this session), decoded at 22.05 kHz, and only the
section plus 2 s either side is analysed (`static/js/section_info.js`, on
top of the onset, tempo, beat and bar code here). The Pi does nothing but
send the file, so its single worker keeps answering the show's polls.
Select at least 4 s for a tempo; 20–30 s gives a steadier one.

## Tempo per section

A long track often changes tempo (a metal battle, then a piano, then an
arpeggio). The track is cut at its strongest section moments into
stretches of at least 30 s, each gets its own tempo and confidence, and
neighbours that agree within 4% are joined again. Beats are tracked in each
stretch with its own tempo, so beat cues and the beat snapping of hits
follow the song. A stretch with no steady beat (confidence under 0.1) gets
no beats.

Each stretch also gets a half/double-time check on its beat grid: off-beats
nearly as strong as the beats suggest double time; every other beat much
weaker suggests half time. Either marks the tempo "could be half or double"
in the hover, and when the other reading matches a neighbouring stretch,
that neighbour's tempo is taken.

### Beats, bars and phrases

Neighbouring stretches whose tempos are within 30% of each other share one
chain of beats, each part at its own tempo, so a tempo change doesn't
leave a short or doubled beat at the seam; a bigger change (a new piece)
starts afresh. Each beat then gets its place in the bar (4/4 is assumed)
and in the phrase:

- **Bars.** In each stretch, the beat of four with the most accent starts
  the bar: how hard the bass hits on it, and how much the sound's colour
  (the octave-band shape, a stand-in for the chord) changes across it. The
  kick alone often can't tell the 1 from the 3; the chord changing on the 1
  can.
- **Phrases** are four bars, counted from the start of a stretch. A drop,
  pull-back or change that lands on a beat starts a new bar and phrase
  there, since a new section starts on its first bar.

`analyse` gives each beat `beatInBar` (0 is the downbeat), `bar`,
`barInPhrase`, `phrase` and `phraseStart`, plus `downbeats` and `phrases`
({ startMs, endMs, bars }); `AudioCues.beatMap(analysis)` gives the times
of each level.

Where the tempos go:

- **Virtual rig.** The preview sends them as `tempo_map` (each stretch at
  the tempo its tracked beats run), and the beats and bars as `beat_map`,
  so effects set to tap or audio speed pulse on the song's beats.
- **The show.** Effects set to audio speed follow the beat the Pi's
  microphone hears, which changes with the music by itself; the analysis
  is not needed there. A timeline cue cannot set a tempo.
- **Code.** `AudioCues.tempoSections`, `tempoAt(analysis, ms)` and
  `tempoMap(analysis)` give them to anything else that wants them.

Intensity layers all move the same brightness channels, so a kick bump
inside a build interrupts the build's rise; the newest fade wins. Strobe
and intensity act on whatever look is up, so they stack on any scene,
palette or running effect.

## What it hears

- **Decoded audio (best).** When you attach the audio, the browser keeps an
  analysis of it in memory until you leave the timeline: loudness, the
  level and onsets of each band, and the spectral centroid, every 10 ms.
  This takes about a second for a five-minute song.
- **Stored waveform.** After a reload only the waveform the Pi stores is
  left (50 ms steps, more on very long tracks). Drops, builds, pull-backs,
  hits and beats still work, more coarsely, and changes are found from the
  loudness alone; the three band kinds, sweeps, the timbre side of changes,
  and a drop after a riser that is as loud as what lands, need the decoded
  audio. **Analyse the audio file…** in the dialog decodes the file
  again in the browser without uploading it.

## How it works

The maths is in `control-server/static/js/audio_cues.js`, a plain script
with no DOM or network access, loaded by the page as `window.AudioCues`. It
uses the standard methods from the music-information-retrieval literature
(the same ones librosa and madmom use), written out in about 1,300 lines so
there's nothing to install or build:

| Step | Method | Function |
|---|---|---|
| Spectrum | Mono mix, decimated to ~22 kHz; 1024-point FFT (Hann) every 10 ms, so ~21 Hz bins | `envelopeFromChannels` |
| Bands | Low 30–150 Hz, mid 150–2000 Hz, high 2–8 kHz, the same edges as the Pi's live audio engine (`audio_react.py`) | |
| Onsets | Log-magnitude spectral flux per band, against 20 ms back with a 3-bin max filter (SuperFlux, Böck & Widmer 2013), peaks above a moving mean + 1.5 sd | `onsetNovelty`, `pickOnsets` |
| Tempo | Autocorrelation of the onset curve (weighted to the kick), with a prior around 120 BPM against half/double picks, refined by a comb over the whole track | `estimateTempo` |
| Beats | Dynamic-programming beat tracking (Ellis 2007, as in librosa's `beat_track`): beats sit on onsets but keep a steady pulse, and follow small tempo drifts. One chain through neighbouring stretches within 30% of each other's tempo, each frame at its stretch's period; where the chain breaks in a quiet stretch it carries on from the best beat a period earlier | `trackBeats`, `trackSectionBeats` |
| Downbeats | Per stretch, the beat of four with the most accent: the low band's flux on the beat plus the octave-band shape's change between the two beats before and the two after, each z-scored | `barPhase`, `beatAccents` |
| Phrases | Four bars from each stretch's start; a drop, pull-back or change within ¼ beat of a beat starts a bar and a phrase there | `barsAndPhrases` |
| Drops, pull-backs | ±6 dB between the 3 s before and after, in 100 ms blocks; a drop also needs a sharp ½ s jump and lands on the nearest strong onset; each says how much each band changed | `findSections` |
| Drop after a build | Where a build ends (from 1.5 s before to 2 s after), the low band jumping ≥ 6 dB in ½ s and staying up over the next 3 s, into a loud part. Only at a build's end, so an ordinary chorus bringing the bass in isn't called a drop; the build then runs up to it. Needs the decoded audio | `findSections` |
| Builds | The slow (2 s) loudness climbing ≥ 6 dB over ≥ 4 s without falling back 1.5 dB, cut at the next drop, ending where it got within 0.25 dB of its top; a climb, not a step (halfway it has done at most 80% of it); or the high band climbing ≥ 8 dB over a steadier level (a riser) | `findSections` |
| Timbre | Per 100 ms, the power in nine octave bands (30 Hz–11 kHz) | `envelopeFromChannels` |
| Changes | Features per 100 ms: loudness, the spectrum's shape (each octave band against the mean of all, so it ignores loudness), brightness (the power-weighted mean octave) and how busy it is (onset flux), each scaled by its spread over the track. Novelty = for each feature the squared change in mean between the blocks before and after, over their pooled variance (so a choppy passage, busy on both sides, scores low), weighted and square-rooted; the mean of a 4 s and a 10 s comparison. Peaks ≥ 0.85, 8 s apart, placed on the sharpest 1.5 s change within 2.5 s and the strongest onset within 0.3 s. A linear-time stand-in for Foote's checkerboard kernel on a self-similarity matrix | `findChanges`, `pickChanges` |
| What changed | The 5 s after against the 5 s before: ±3 dB louder/quieter, ±0.3 octave brighter/darker, a band ±5 dB against the rest (bass/mids/highs in or out), 1.5× busier or calmer; the three biggest | `describeChange` |
| Sweeps | Brightness climbing ≥ 1 octave over ≥ 6 s without falling back ½ octave, with the loudness within 4 dB | `analyse` |
| Bursts | Three or more drops and pull-backs each within 15 s of the next → the biggest; overlapping builds → the bigger; builds 3 s apart with no drop between → one | `mergeBursts` |
| Dip before | Up to 6 s back from a drop or change, the quietest point of the 0.3 s level; a dip when it is ≥ 8 dB under the 3 s before it and the moment comes back up as far, starting where the level first fell 3 dB under. Still quiet 6 s back is a quiet passage, not a dip | `dipBefore` |
| Ending | A pull-back in the last 20 s (or tenth) that falls below −40 dB or 20 dB under the track's typical level | `splitEnding` |
| Tempo per section | Cut at the strongest drops, pull-backs and changes into stretches ≥ 30 s; `estimateTempo` on each; join neighbours within 4%; half/double from comb scores on the found grid (off-beats ≥ 85% of the beats; alternate beats ≥ 60% weaker) | `tempoSections` |
| Snap | Candidates within 6 s (a dip's start at 0.95 of its moment's size), weighed size × (1 − ½(distance / 6 s)²); else a local peak of the novelty curve ≥ 0.5; else the strongest onset within 1.5 s | `snapToHint` |
| Cues | Analysis + mapping → suggestions, de-duplicated and capped at 400 | `proposeCues` |

Tests: `node --test control-server/tests/js/*.test.js` (synthetic click
tracks, a tempo push kept in one chain and a jump started afresh, bars
from a kick on 1 and 3 with the chord moving on the 1, phrases, tones in
each band, kicks against hats, a drifting tempo, a song-shaped signal, a riser, and a riser into a kick-and-bass drop; tones
that change colour at a steady level, a sweep, 120 BPM into 90 BPM, a
choppy passage, a fade-out, snapping, plus the mapping rules; CI runs them
in the JS job).

### Tuning on a real show

The thresholds were tuned on the eleven tracks of a theatre show (65
minutes, Shadow World, #227), against 43 landmarks from its cue sheet,
counting a landmark found when a drop, pull-back, change, or a build's start
or peak is within 3 s of it:

| | Landmarks found | Drops, pull-backs, builds and changes | Snap from the landmark time |
|---|---|---|---|
| Before (#200) | 34 / 43 | 127 (1.7 a minute) | n/a |
| After (#227) | 39 / 43 | 124 (1.7 a minute) | 39 / 43 (75 / 86 from 3 s off) |

A second check used 25 song switches placed by hand in six of the tracks
(not read off any analysis), counting a dip's start as found too:

| | Switches found | Snap from the switch time |
|---|---|---|
| Before (#200) | 18 / 25 | n/a |
| After (#227) | 21 / 25 | 20 / 25 (38 / 50 from 3 s off) |

The four left are 3.5–5 s off, not missing. The songs are not in the
repository.

The beats were checked on the same eleven tracks (with no hand-marked
beats to compare against, so against the music's own onsets):

| | Beats on the onsets' best phase (8 s windows) | Short or doubled beats at tempo changes | Tempo map against the beats | Drops and changes on a downbeat (chance 25%) |
|---|---|---|---|---|
| Before | 88% | 13 of 22 | 0.25 beat a minute adrift (worst 4.3) | 48% (26 / 50) |
| After | 89% | 7 of 22 | none | 74% (37 / 50) |

The downbeat count leaves out the moments' own restart of the bar count,
which would put every one of them on a downbeat by construction.

## Libraries considered

The analysis is written in-house rather than vendored. These were the
options, and why none was a better fit:

| Library | Licence | What it offers | Why not here |
|---|---|---|---|
| [Essentia.js](https://mtg.github.io/essentia.js/) | AGPL-3.0 | The most complete: beat tracking, onset detection, key, danceability, as WebAssembly | Third-party AGPL code would stop us offering the app under any other terms; several MB of WASM for a Pi 3 to serve |
| [Meyda](https://meyda.js.org/) | MIT | Per-frame audio features (RMS, spectral flux, centroid, MFCC) in the browser | Features only: no onset picking, tempo or beats, which is most of the work. Its spectral flux is what we compute per band |
| [web-audio-beat-detector](https://github.com/chrisguttandin/web-audio-beat-detector) | MIT | Tempo and first-beat offset from an AudioBuffer | Tempo only; a low-pass and peak-interval method, less precise than autocorrelation plus beat tracking |
| [aubio](https://aubio.org/) | GPL-3.0 | Onsets, tempo, beats in C, with Python bindings | GPL, no wheels, and analysing a track on the Pi means uploading it and slow work on a Pi 3. The live mic used it until `onset_detect.py` replaced it |
| [librosa](https://librosa.org/) | ISC | The reference Python implementations of onset strength and `beat_track` | Python, so it would run on the Pi or a workstation, not the browser. The methods here follow it |
| [madmom](https://github.com/CPJKU/madmom) | BSD (code), CC BY-NC-SA (models) | State-of-the-art neural beat and downbeat tracking | Python plus non-commercial models; too heavy for the Pi |

If a later version wants neural downbeat tracking or key detection,
madmom or Essentia on a workstation, writing cues through the API, is the
route to take.
