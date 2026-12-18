# MIDI controllers

Plug a USB MIDI controller (an Akai MIDI Mix, a Korg nanoKONTROL2, a pad
controller or a keyboard) into the Pi and its faders and buttons can drive
the rig: a fader on a fixture's dimmer or on the master, a button on a scene,
a chase or blackout, a pad that flashes a group while you hold it.

## 1. Plug it in

Any class-compliant USB MIDI device works; nothing to install. The Pi picks
it up within a couple of seconds, and again after you unplug and replug it.

Open the **MIDI** tab (under More on a phone). **Controllers** lists what is
connected. If it says MIDI is off, python-rtmidi isn't installed on the Pi:
run `bash scripts/deploy.sh` from your Mac, which installs the control
server's requirements.

## 2. Bind a control

1. Press **Learn**.
2. Move a fader or knob, or press a button or pad, on the controller.
3. Choose what it does, optionally give it a name, and **Save**.

| Control | Can do |
|---|---|
| Fader or knob (sends CC) | **A fixture channel**: any channel of any fixture, labelled from its profile. Under **Range** you can limit it, for example 0–180 so a fader never goes to full. **Master dimmer**: every fixture's brightness. |
| Button or pad (sends notes) | **Recall a scene.** **Start / stop a chase**: one press starts it, the next stops it. **Blackout.** **Cue stack GO** and **Cue stack Back**, for the active stack or a chosen one ([CUE_STACKS.md](CUE_STACKS.md)); a MIDI foot pedal makes a hands-free GO. **Effect on/off** starts or stops a saved effect ([EFFECTS.md](EFFECTS.md)). **Flash a group while held**: the group's dimmers go to full (or a level you set) from note on to note off, on top of whatever is running; with **Solo**, every other fixture goes dark while it's held ([EFFECTS.md](EFFECTS.md#flash)). |

A binding listens to the MIDI channel the control used when you learned it.
Each binding shows the control's live value, and **Edit** changes what it
does.

**Controls you've moved** lists everything the controllers have sent since
the server started, with live values, so you can see which number a fader
sends before binding it. Anything not bound yet has a **Bind** button.

## 3. What gets saved

Bindings are stored on the Pi in `~/.qlcplus/midi_mappings.json` and survive
restarts and deploys. They aren't tied to one controller: a binding for CC 21
on channel 1 answers any controller that sends CC 21 on channel 1.

## MIDI clock

Lighting can follow the tempo of a DAW, a drum machine or DJ software that
sends MIDI clock. On the **Audio** tab, under **What sets the tempo**, pick
the port in **MIDI clock comes from**. From then on every effect on tap or
audio tempo, and every audio-tempo chase, follows one tempo, and MIDI clock
comes first. The same list sets what takes over if the clock stops coming
([AUDIO_REACTIVE.md](AUDIO_REACTIVE.md#what-sets-the-tempo)).

- **Where the beat is.** The clock itself only says how fast. Start and Song
  Position say where the beat falls, so press Stop and then Start in the
  sending software after picking the port. Until then the tempo is right but
  the lights may land between the beats, and the tab says so.
- **Stop** holds the last tempo. Start again lines the beat up again.
- **If the clock vanishes** (the cable, the software, the port), the next
  source takes over in two to three seconds.
- It counts beats, not bars.
- Clock ticks don't show under **Controls you've moved** and can't be bound.
  The server only listens for them on the port you picked. Notes and faders
  on that port work as before.
- The port is found again after a replug, by its name.

A Pi gets MIDI clock from a USB MIDI interface, or from a computer through
one; it doesn't appear to a computer as a MIDI device itself.

## MIDI timecode

The server ignores MIDI timecode (quarter-frames and full-frame SysEx) on
every port. An extension may listen for it on one port it names
([EXTENSIONS.md](EXTENSIONS.md#midi-timecode)); nothing else on that port
changes. Without one, a cue list can still follow another app's time over
OSC or HTTP (`/cue_list/<id>/time`, see [OSC.md](OSC.md)).

## Trying it without a controller

On a Mac, a script can stand in for a controller: python-rtmidi can open a
virtual MIDI port, which the control server running on the same Mac sees as
a plugged-in device.

```python
import time, rtmidi
out = rtmidi.MidiOut()
out.open_virtual_port("Test controller")
time.sleep(3)                                  # let the server find it
for v in range(128):                           # move CC 21 from bottom to top
    out.send_message([0xB0, 21, v]); time.sleep(0.005)
out.send_message([0x90, 36, 100])              # press note 36
```

Run the control server locally with `MOCK_DMX=1` (no rig needed), open the
MIDI tab, press **Learn** and run the script.

## API

| Method | Path | |
|---|---|---|
| GET | `/api/midi/devices` | Connected input ports (probes rtmidi) |
| GET | `/api/connections` | The Connections tab: whether a controller is there, and its last ten messages |
| GET | `/api/midi/monitor?after=<seq>` | What the MIDI tab polls: open ports, messages newer than `seq`, latest value per control |
| GET | `/api/midi/mappings` | All bindings |
| POST | `/api/midi/mappings` | Add one: `{"name", "input": {"type": "cc"\|"note", "channel": 0-15\|null, "number": 0-127}, "action": {...}}` |
| PATCH / DELETE | `/api/midi/mappings/<id>` | Change or remove one |
| GET | `/api/midi/state` | Last raw value per binding |

Actions: `{"type": "channel", "fixture_id", "channel_offset", "out_min", "out_max"}`,
`{"type": "master"}`, `{"type": "scene", "scene_id"}`,
`{"type": "chase_toggle", "chase_id"}`, `{"type": "blackout"}`,
`{"type": "stack_go"}` and `{"type": "stack_back"}` (optional `"stack_id"`), and
`{"type": "effect_toggle", "effect_id": "2"}`, and
`{"type": "flash", "group": "Front", "level": 0-255, "solo": false}` (level
defaults to 255). Faders take
`channel` and `master`; buttons take the rest.
