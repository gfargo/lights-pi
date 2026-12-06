# Suggest cues from the audio

A timeline (cue list) with its audio attached can propose cues from the
track: changes on drops, slow builds where it climbs, pull-backs where it
falls quiet, and hits on the kick, the snare and the hats. Each kind of
moment can fire several things at once: a scene, an intensity bump, a strobe
of the current look, an effect on top. The analysis runs in your browser.
Nothing goes to the rig and nothing is saved until you add the cues and press
**Save**.

## Using it

1. Open a timeline and **Attach…** its audio. (A timeline that already has a
   waveform works too; see [What it hears](#what-it-hears).)
2. Press **Suggest cues…** in the toolbar. The dialog shows the length, an
   approximate BPM, the drops, builds and pull-backs it found, and how many
   onsets there are in the low, mid and high bands.
3. Give each kind of moment one or more **layers**. They fire together, in
   order, at that moment:

   | Moment | What it is |
   |---|---|
   | **Drops** | A sudden jump in loudness: a chorus or drop landing. Also the classic dance drop at the end of a build, where the kick and bass land as the riser stops, even when the riser was as loud overall. The hover says which band jumped most (a bass drop, say). |
   | **Pull-backs** | A sudden or steady fall: a breakdown, a verse, the end. |
   | **Builds** | Loudness climbing for 4 s or more, or a riser in the highs over a steady level, up to the next drop. |
   | **Hits** | The strongest onsets across the whole spectrum, moved onto the beat when within 70 ms. |
   | **Kick / bass** | Onsets in the lows (30–150 Hz), moved onto the beat. |
   | **Snare / mids** | Onsets in the mids (150 Hz–2 kHz): snares, claps, stabs, vocal entries. |
   | **Hats / highs** | Onsets in the highs (2–8 kHz): hi-hats, cymbals, shakers. |
   | **Beats** | The tracked beat in the louder parts: every beat, 2, 4 (bar) or 8. |

   Hits and the three bands have **How many**: Few (the biggest, 4 s apart),
   Some (2 s), Many (1 s) or Nearly all (¼ s).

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
½ s of a drop or pull-back, and beat cues give way to any hit.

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
  hits and beats still work, more coarsely; the three band kinds, and a
  drop after a riser that is as loud as what lands, need the decoded audio. **Analyse the audio file…** in the dialog decodes the file
  again in the browser without uploading it.

## How it works

The maths is in `control-server/static/js/audio_cues.js`, a plain script
with no DOM or network access, loaded by the page as `window.AudioCues`. It
uses the standard methods from the music-information-retrieval literature
(the same ones librosa and madmom use), written out in about 750 lines so
there's nothing to install or build:

| Step | Method | Function |
|---|---|---|
| Spectrum | Mono mix, decimated to ~22 kHz; 1024-point FFT (Hann) every 10 ms, so ~21 Hz bins | `envelopeFromChannels` |
| Bands | Low 30–150 Hz, mid 150–2000 Hz, high 2–8 kHz, the same edges as the Pi's live audio engine (`audio_react.py`) | |
| Onsets | Log-magnitude spectral flux per band, against 20 ms back with a 3-bin max filter (SuperFlux, Böck & Widmer 2013), peaks above a moving mean + 1.5 sd | `onsetNovelty`, `pickOnsets` |
| Tempo | Autocorrelation of the onset curve (weighted to the kick), with a prior around 120 BPM against half/double picks, refined by a comb over the whole track | `estimateTempo` |
| Beats | Dynamic-programming beat tracking (Ellis 2007, as in librosa's `beat_track`): beats sit on onsets but keep a steady pulse, and follow small tempo drifts | `trackBeats` |
| Downbeats | The beat of four with the most kick energy | `analyse` |
| Drops, pull-backs | ±6 dB between the 3 s before and after, in 100 ms blocks; a drop also needs a sharp ½ s jump and lands on the nearest strong onset; each says how much each band changed | `findSections` |
| Drop after a build | Where a build ends (from 1.5 s before to 2 s after), the low band jumping ≥ 6 dB in ½ s and staying up over the next 3 s, into a loud part. Only at a build's end, so an ordinary chorus bringing the bass in isn't called a drop; the build then runs up to it. Needs the decoded audio | `findSections` |
| Builds | The slow (2 s) loudness climbing ≥ 6 dB over ≥ 4 s without falling back 1.5 dB, cut at the next drop; or the high band climbing ≥ 8 dB over a steadier level (a riser) | `findSections` |
| Cues | Analysis + mapping → suggestions, de-duplicated and capped at 400 | `proposeCues` |

Tests: `node --test control-server/tests/js/*.test.js` (synthetic click
tracks, tones in each band, kicks against hats, a drifting tempo, a
song-shaped signal, a riser, and a riser into a kick-and-bass drop, plus the mapping rules; CI runs them in the
JS job).

## Libraries considered

The analysis is written in-house rather than vendored. These were the
options, and why none was a better fit:

| Library | Licence | What it offers | Why not here |
|---|---|---|---|
| [Essentia.js](https://mtg.github.io/essentia.js/) | AGPL-3.0 | The most complete: beat tracking, onset detection, key, danceability, as WebAssembly | AGPL would bind the whole app, which is MIT and serves the page; several MB of WASM for a Pi 3 to serve |
| [Meyda](https://meyda.js.org/) | MIT | Per-frame audio features (RMS, spectral flux, centroid, MFCC) in the browser | Features only: no onset picking, tempo or beats, which is most of the work. Its spectral flux is what we compute per band |
| [web-audio-beat-detector](https://github.com/chrisguttandin/web-audio-beat-detector) | MIT | Tempo and first-beat offset from an AudioBuffer | Tempo only; a low-pass and peak-interval method, less precise than autocorrelation plus beat tracking |
| [aubio](https://aubio.org/) | GPL-3.0 | Onsets, tempo, beats in C, with Python bindings | Already on the Pi for the live mic, but analysing a track there means uploading it and slow work on a Pi 3 |
| [librosa](https://librosa.org/) | ISC | The reference Python implementations of onset strength and `beat_track` | Python, so it would run on the Pi or a workstation, not the browser. The methods here follow it |
| [madmom](https://github.com/CPJKU/madmom) | BSD (code), CC BY-NC-SA (models) | State-of-the-art neural beat and downbeat tracking | Python plus non-commercial models; too heavy for the Pi |

If a later version wants neural downbeat tracking or key detection,
madmom or Essentia on a workstation, writing cues through the API, is the
route to take.
