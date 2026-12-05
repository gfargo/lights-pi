# Suggest cues from the audio

A timeline (cue list) with its audio attached can propose cues from the
track: hits on the strongest beats, a slow fade where the track builds, a
change where it drops, and a pull-back where it falls quiet. The analysis
runs in your browser. Nothing goes to the rig and nothing is saved until you
add the cues and press **Save**.

## Using it

1. Open a timeline and **Attach…** its audio. (A timeline that already has a
   waveform works too; see [Timing](#timing).)
2. Press **Suggest cues…** in the toolbar. The dialog shows what it found:
   the length, an approximate BPM, and how many drops, builds, pull-backs
   and hits there are.
3. Pick what each kind of moment does:

   | Moment | What it is | Good mappings |
   |---|---|---|
   | **Drops** | A sudden jump in loudness: a chorus or drop landing | A bright scene, fade 0 |
   | **Pull-backs** | A sudden or steady fall: a breakdown, a verse, the end | A dim scene or palette, fade 1–3 s |
   | **Builds** | Loudness climbing for 4 s or more, up to the next drop | A scene or palette (it fades across the whole build), or a strobe that runs to the end of the build |
   | **Hits** | The strongest single hits (drums, accents), moved onto the beat when within 70 ms | A short strobe (rate and length), Few / Some / Many |
   | **Beats** | The beat grid in the louder parts, every beat, 2, 4 (bar) or 8 | A palette or an effect; off by default |

   Each can be a scene (with fade), a palette (with fade), start or stop an
   effect, a strobe, a blackout, or nothing. The mapping is remembered in
   this browser.
4. **Show on the timeline.** The suggestions appear in a cyan dashed lane
   under the cues, with a dashed line up to where they'd land. Hover one to
   see what it adds. Click one to skip it (or keep it again); the chips in
   the bar below skip or keep a whole kind at once.
5. **Add N cues** puts the kept ones on the timeline, selected, so you can
   move or delete them like any other cue. **Discard** drops them all.
   **Change…** goes back to the mapping.
6. **Save.**

When two moments land together, the bigger one wins: a drop beats a hit at
the same time, a hit beats a beat cue.

A strobe hit is two cues: strobe on at the hit, strobe off after its length.
A build mapped to a scene is one cue with a fade as long as the build.

## Timing

- **Decoded audio (best).** When you attach the audio, the browser keeps a
  10 ms loudness envelope of it in memory until you leave the timeline.
  Onsets come from rises in overall and high-frequency energy at that
  resolution.
- **Stored waveform.** After a reload only the waveform the Pi stores is
  left (50 ms steps, more on very long tracks). Suggestions still work, but
  hits and beats are coarser. **Analyse the audio file…** in the dialog
  decodes the file again in the browser without uploading it.

The tempo is one steady BPM for the whole track (autocorrelation of the
onsets, refined over the whole track). Songs that change tempo get a grid
that drifts; hits still land on their own onsets.

## How it works

The maths is in `control-server/static/js/audio_cues.js`, a plain script
with no DOM or network access, loaded by the page as `window.AudioCues`:

| Step | Function |
|---|---|
| Loudness and high-pass energy per 10 ms | `envelopeFromChannels(channels, sampleRate)` |
| Loudness from the stored waveform | `envelopeFromPeaks(peaks, resolutionMs)` |
| Onset curve (rectified energy rise) | `onsetNovelty(env)` |
| Onsets (peaks above a moving mean + 1.5 sd) | `pickOnsets(novelty, hopMs)` |
| Tempo and beat phase | `estimateTempo(novelty, hopMs)`, `beatGrid(tempo, durationMs)` |
| Drops, pull-backs (±6 dB between the 3 s before and after) and builds (≥ 6 dB rise over ≥ 4 s) | `findSections(env)` |
| All of the above | `analyse(env)` |
| Analysis + mapping → suggested cues | `proposeCues(analysis, mapping)` |

Tests: `node --test 'control-server/tests/js/*.test.js'` (synthetic click
tracks and a song-shaped signal; CI runs them in the JS job).
