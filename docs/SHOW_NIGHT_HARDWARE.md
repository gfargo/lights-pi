# Show-night hardware and network checklist

The software can warn about a weak power supply or a bad network, but it
can't make up for one. Under-voltage can corrupt the SD card and reset the
USB bus, which drops the DMX interface in the middle of a show (#144). This
page is what to set up in the hardware and the network, and what to check on
the night. The software side is in [PRESHOW.md](PRESHOW.md) (the pre-show
check) and [RIG_RUN_SHEET.md](RIG_RUN_SHEET.md) (trying the whole rig).

## Power

- **Use the official supply for your model**, at 5.1 V:

  | Pi | Supply |
  |---|---|
  | Pi 3 | 2.5 A |
  | Pi 4 | 3 A |
  | Pi 5 | 5 A (27 W) |

  A phone charger that says 5 V / 2 A is not the same thing. Under load the
  voltage at the Pi sags below what the label promises.
- **Use a short, thick cable** between the supply and the Pi. Thin or long
  cables drop voltage. Skip any cable with an inline switch or a loose plug.
- **Optional: a UPS HAT or a power bank with pass-through.** Either rides
  through a brief dip or a cable knock. Pass-through banks vary a lot, and
  some drop to battery for a moment when you plug or unplug them, so test
  yours by pulling the wall plug while the lights are running. A bank that
  reboots the Pi in that test is no help on the night.
- **Optional: power the DMX interface from a powered USB hub.** The ENTTEC
  and anything else on the Pi's USB ports all draw from the same supply. If
  under-voltage keeps happening with a good supply and cable, put the
  interface on a powered hub, and plug the Pi's own supply straight into the
  wall. A Pi 5 on a supply smaller than 5 A limits its USB ports to 600 mA in
  total, which is the same fix (see [PRESHOW.md](PRESHOW.md)).

### Reading the under-voltage warning

Pi health and the **Power** line of the pre-show check read the same things:

- **Right now:** under-voltage or throttling is happening at this moment.
  The pre-show check fails on this.
- **Since boot:** it happened at least once since the Pi started, even if
  it's fine now. The check warns.
- **Brown-outs in the last day:** counts for the last hour and the last day,
  and the longest one, read from the kernel log. This is the best guide to
  whether a change helped.

If any of them show up:

1. Swap in the official supply for your model, and a shorter cable. This
   fixes most cases.
2. Unplug other USB devices you don't need, and try the DMX interface on a
   powered hub.
3. Run the pre-show check again and compare the day count. "Since boot"
   only clears with a reboot, so look at the hour count after a change.
4. If you can't fix it before the show, tell whoever runs it, and turn on
   the read-only filesystem below so a brown-out can't damage the card.

The meaning of each check is in [PRESHOW.md](PRESHOW.md). A card that
reports errors, or a DMX interface that vanishes, is under
[Troubleshooting](TROUBLESHOOTING.md).

## Network

- **Best: Ethernet to the Pi.** Where the venue has a switch or a router
  with a free port, plug the Pi in with a cable. It removes the radio from
  the list of things that can go wrong. The iPad can stay on Wi-Fi.
- **Next: a dedicated access point for the show**, one that only your gear
  uses (the Pi, the iPad, a laptop). Venue Wi-Fi is shared with an audience
  and often blocks device-to-device traffic, or changes channel mid-show.
  Set the Pi to join it ahead of time with NetworkManager, as described in
  [WIFI_RELIABILITY.md](WIFI_RELIABILITY.md), and check from the iPad that
  the Pi answers.
- **Wi-Fi only:** use 2.4 GHz, install the watchdog and keep the Pi close
  to the access point. Signal under 45% is a warning in the pre-show check,
  and under 25% fails. The tuning and the recovery steps are in
  [WIFI_RELIABILITY.md](WIFI_RELIABILITY.md).
- **Know the address you'll open** before the doors open. The Network line
  in the pre-show check shows it. `lights.local` can fail on a venue
  network, so have the IP address written down too.
- **If the network drops mid-show,** the lights keep doing what they were
  doing. You lose the iPad's control until it reconnects.

## Read-only filesystem for show nights (optional)

> **Status:** this is a manual step you choose to take. It is not part of
> the install, nothing in lights-pi turns it on, and it has **not been tested
> on the studio Pi**. Try it on a night with no show first.

A power cut while the card is being written is the usual way an SD card
gets corrupted. With the overlay filesystem on, the card is not written to
at all: the system's files are read from the card, and everything that
would be written goes to memory instead. Pull the plug and the card is as
it was.

### Turn it on

Only after the show is saved and backed up (see below):

```bash
./lightsctl.sh ssh
sudo raspi-config nonint enable_overlayfs
sudo reboot
```

The first time, `raspi-config` installs the `overlayroot` package, so the
Pi needs internet for that one step. It refuses to enable the overlay on a
Pi with 256 MB of RAM or less. The change is made in the boot command line
and takes effect after the reboot, so nothing changes until you reboot.

Check that it worked after the reboot. This prints `0` when the overlay is
active and `1` when it isn't:

```bash
sudo raspi-config nonint get_overlay_now
```

You can also do this in the menu: `sudo raspi-config`, then **Performance
Options**, then **Overlay File System**. It asks about a write-protected
boot partition too. You don't need that for this.

### Turn it off

Before any update, deploy or change you want to keep:

```bash
sudo raspi-config nonint disable_overlayfs
sudo reboot
```

Run `get_overlay_now` again after the reboot and confirm it prints `1`
before you change anything. If you set the boot partition to read-only in
the menu, `raspi-config` can't change that while the overlay is on, so
turn the overlay off first.

### What it means for the server

**While the overlay is on, nothing the server saves survives a reboot or a
power cut.** The server doesn't know and doesn't warn you. It saves as
usual, and the files are gone the next time the Pi starts. That includes:

- the workspace, groups, scenes, palettes and effects;
- cue stacks, cue lists, timelines and rehearsal notes;
- chat history;
- the last look, show state and settings;
- snapshots, uploaded song audio and anything the nightly backup writes on
  the Pi;
- logs, and any Wi-Fi network you add.

Memory fills up as well. A long run of saved files, audio and logs can use
up the RAM that backs the overlay, so don't upload songs or make large
changes on a show night.

The pre-show check can't see this. Its SD card check writes a small file,
reads it back and deletes it, and that passes on an overlay. Don't expect it to
flag the overlay.

### Order of work

1. Finish the show: cues, looks, settings, everything.
2. **Save a snapshot** (Check, Show snapshots) and **download it** so there's
   a copy off the Pi. Run `./lightsctl.sh backup` as well.
3. Enable the overlay and reboot. Run the pre-show check.
4. Run the show.
5. Afterwards, **before** deploying, updating or editing anything, disable
   the overlay and reboot.

`bash scripts/deploy.sh` with the overlay on looks as if it works: the files
copy, the service restarts and `/healthz` answers. The next reboot puts the
old code back. Turn the overlay off first. `./lightsctl.sh update` (OS
packages) has the same problem.

If you find the Pi back on old data and don't know why, check
`get_overlay_now` first.

## Pre-show hardware checklist

On the night, in this order:

1. [ ] The supply is the official one for the model and the cable is the
   short one. Nothing else is on the same adapter.
2. [ ] The Pi's supply goes into the wall (or the UPS, if you use one), not
   a switched strip that someone might turn off.
3. [ ] The DMX interface is plugged in, and the DMX cable and the
   transmitter are connected and powered. Transmitter in Transmit mode, if
   you use one.
4. [ ] Ethernet is plugged in, or the show access point is up and the Pi has
   joined it.
5. [ ] The iPad opens the Pi's address, and you have the address written
   down.
6. [ ] Run **Check, Run check**. The Power line has no brown-outs in the
   last hour and no under-voltage right now. Network and DMX interface are
   green.
7. [ ] Walk the fixtures with **Flash** and mark each one.
8. [ ] The show is saved, a snapshot is downloaded and the backup has run.
9. [ ] If you're using the read-only filesystem: enabled, rebooted, and
   `get_overlay_now` prints `0`. Run the pre-show check once more after the
   reboot.
10. [ ] Screen Auto-Lock on the iPad is off, and show mode is open.

After the show, if the overlay was on: disable it and reboot before you
change anything.

## Sources

The `raspi-config` commands above come from Raspberry Pi's own script, in
the `trixie` branch of the `RPi-Distro/raspi-config` repository on GitHub:
the functions `enable_overlayfs`, `disable_overlayfs` and `get_overlay_now`,
which `raspi-config nonint` runs. The overlay is the `overlayroot` package,
set up with `overlayroot=tmpfs` on the kernel command line. The supply
ratings are the official ones for each model.
