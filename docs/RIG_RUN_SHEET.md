# Rig run sheet

One sitting at the real rig that tries everything that has only been tested
in software: the pre-show check, palettes and effects, cue stacks in show
mode on the iPad, a MIDI controller, TouchOSC, QLab and the microphone.
Allow two to three hours, plus the length of a real show for step 4.

Each step says what to do and what a pass looks like. Note anything that
doesn't pass in the results table at the end, and open an issue for it.

You need: the iPad (or a phone) on the same network as the Pi, a USB MIDI
controller, a USB microphone, a Mac with QLab if you use it, and TouchOSC
on the iPad.

## 0. Before you start

1. Deploy the current `main`: `bash scripts/deploy.sh`, then hard-refresh
   the browser.
2. **Diagnostics → Show snapshots → Save snapshot**, named "Before rig
   test". Step 9 puts everything back from it.
3. On the iPad: **Settings → Display → Auto-Lock → Never** for the session,
   and add `http://<pi>:5000/show` to the home screen.
4. Check OSC can reach the Pi (needed for steps 6 and 7):

   ```bash
   ./lightsctl.sh ssh
   sudo ufw status | grep 8000
   ```

   If there's no `8000/udp ALLOW` line: `sudo ufw allow 8000/udp comment 'OSC (TouchOSC, QLab)'`.

## 1. Pre-show check

**Diagnostics → Run check.** Then the **fixture walk**: press **Flash** on
each fixture, look at the stage, and mark **Works** or **Doesn't**.

**Pass:**
- The verdict is **Ready**, or **Ready with warnings** where the only warnings
  are Power (expected until the supply is replaced, #144) or DMX output
  before anything has been sent.
- Every fixture pulses once and goes back to its level.
- The QLC+ card in Pi health says "Connection fix included".
- **DMX read-back** is ✓ (first run against the real QLC+: it writes to
  channel 512, which nothing uses, and nothing on stage should move). If it
  fails with "QLC+ output 0", note it: QLC+ may not report unpatched
  channels, and the test needs another channel.
- **Show data** has no problems (✕). Note any warnings.

Write down the Power line's brown-out counts; step 4 compares against them.

## 2. Palettes and effects

On the **Show** tab, under **Palettes**:

1. Set a warm colour on all fixtures and save a **colour** palette, "Warm".
2. Set the dimmers to about half and save an **intensity** palette, "Half".
3. Change the rig, then **Apply** each palette.

**Pass:** Warm changes only colour and leaves the dimmers alone; Half
changes only the dimmers.

On the **Tools** tab, under **Effects**:

4. Make a **Dimmer wave** on all fixtures with **Spread** 1, at 120 BPM, and
   **Start** it.
5. Press **Tap** on a beat a few times and switch its speed to tap tempo.
6. While it runs, recall a scene.
7. Press **Blackout**, then bring the look back.
8. Start it again, then **Stop**.

**Pass:**
- The wave travels from one end of the line to the other.
- Tap tempo changes the speed without a jump.
- A scene recalled under the wave changes the look while the wave keeps moving.
- Blackout stops the effect.
- **Stop** puts the channels back to the look underneath.

## 3. Cue stack in show mode on the iPad

Build a stack (**Show → New cue stack**) with five cues:

| Cue | Look | Fade | Other |
|---|---|---|---|
| 1 | Recorded look (**Record current look**) | 3 s | Note: "house to half" |
| 2 | Palette "Warm" | 5 s | Out 10 s |
| 3 | A scene | 0 (snap) | Follow 4 s |
| 4 | A scene | 2 s | Starts the Dimmer wave |
| 5 | Recorded dark look | 8 s | Stops all effects |

Open the home-screen icon on the iPad, pick the stack, and run it:

- **GO** through all five cues.
- Press **GO** again in the middle of a fade.
- Press **Back**.
- Press **Blackout**, then hold **restore**.
- If you have a Bluetooth page-turner, use it for GO and Back.
- Switch the iPad's Wi-Fi off for five seconds, then on again.
- Mid-show, from the Mac: `./lightsctl.sh ssh` then
  `sudo systemctl restart lighting-control`.

**Pass:**
- Each fade takes its own time, and cue 2's levels going down take longer
  than its levels going up.
- Cue 3 snaps and cue 4 follows by itself after 4 s.
- Cue 4 starts the wave, and cue 5 stops it.
- GO during a fade carries on from where the lights are, without a jump.
- Blackout shows the red banner until GO, or until a hold on restore fades
  back to the current cue.
- With Wi-Fi off, a red banner appears within about 2 s and GO, Back and
  Blackout are disabled. "Reconnected" shows when it's back.
- After the restart, the stack is on the same cue and the next GO is the
  right one. If the wave was running, **Hold to resume** offers it.
- The screen stays on throughout.

## 4. A full-length show

Run the stack (or the real show) for as long as a real performance, from
the iPad only.

**Pass:**
- No missed GO and no disconnect banners.
- The lights never stop responding.
- Run the pre-show check again at the end: the brown-out counts may be
  higher than in step 1 (until #144 is fixed), but nothing reports as
  failing.

## 5. MIDI controller

Plug the controller into the Pi and open the **MIDI** tab.

1. It appears under **Controllers** within a few seconds.
2. **Learn** a fader as **Master dimmer**.
3. **Learn** a fader on one fixture's dimmer, with **Range** 0–180.
4. **Learn** three buttons: a scene, **Cue stack GO**, and **Effect on/off**
   on the Dimmer wave.
5. Unplug the controller and plug it back in.

**Pass:**
- The master fader dims the whole rig.
- The ranged fader stops short of full.
- Each button does its one job.
- GO from MIDI appears in show mode within half a second.
- After replugging, the bindings work again without reloading anything.

## 6. TouchOSC on the iPad

This needs the layout from [PR #131](https://github.com/gfargo/lights-pi/pull/131).
Once it's merged and deployed, download the layout from **Diagnostics → OSC
→ Download layout (.tosc)**. Until then, use a file built for this rig.

1. In TouchOSC: add an **OSC** connection over **UDP**: host = the Pi's
   address from the OSC panel, send port `8000`, receive port `9000`.
2. Open the layout and go to Play mode.
3. Tap a scene. Change a channel in the Console, then tap the same scene again.
4. Drag the **MASTER** fader slowly, then quickly.
5. Use the **Faders** tab on a couple of channels.
6. Press **BLACKOUT**.
7. Press **GO** and **STOP**. They start and stop the cue list (`/cue/go`),
   not the cue stack.

**Pass:**
- Both tabs show their names and every control fits on screen.
- A tapped scene button stays lit, and the previous one goes dark.
- Tapping it again re-applies the scene.
- The master fader follows your finger without jitter or pulling back, and
  it moves by itself when the master changes from the web UI.
- Each message shows up in the OSC panel's recent messages.

If all of that passes, mark #131 ready for review.

## 7. QLab

1. **Workspace Settings → Network**: add an OSC destination, the Pi's
   address, port `8000`.
2. Add **Network** cues for `/scene/<name>`, `/stack/go` and `/blackout`,
   and fire them.
3. If you run timed cue lists against QLab's clock: send
   `/cue_list/<name>/time` from a timeline a few times a second, scrub the
   playhead, then stop it.

**Pass:**
- Each cue does its job and appears in the OSC panel.
- The cue list follows the playhead, jumps when it jumps, and holds about
  half a second after the messages stop.

## 8. Microphone

Plug the mic straight into the Pi (not through a long hub).

```bash
./lightsctl.sh ssh
arecord -l
```

Then on the **Audio** tab:

1. **Enable mic**, and **Calibrate** with the room at its normal noise.
2. **Flash on hits**, with **React to** set to kick, then snare.
3. **Colour follows loudness.**
4. **Bands to fixtures**, after placing the fixtures on the **Stage** plan.
5. **Audio-tempo chase** on one chase, then **Stop**.
6. **Disable.**

**Pass:**
- `arecord -l` lists the mic, and the BPM settles within a few bars.
- Talking and footsteps don't trigger flashes after calibrating.
- Kicks and snares trigger their own flashes.
- Colour moves from blue toward amber as the music gets louder.
- Each third of the stage follows its band.
- The chase steps on the beat.
- **Disable** puts back the look from before.
- The pre-show check's Power line doesn't get noticeably worse with the
  mic plugged in.

## 9. Afterwards

- To put the show back as it was, use **Diagnostics → Show snapshots** and
  **Restore** "Before rig test". Restoring saves an automatic "Before
  restoring" snapshot first, so it can be undone.
- Set the iPad's Auto-Lock back.

## Results

| Step | Pass / fail | Notes |
|---|---|---|
| 1. Pre-show check | | Brown-outs (hour / day): |
| 2. Palettes and effects | | |
| 3. Show mode | | |
| 4. Full-length show | | Brown-outs after: |
| 5. MIDI | | Controller: |
| 6. TouchOSC | | |
| 7. QLab | | |
| 8. Microphone | | Mic: |
