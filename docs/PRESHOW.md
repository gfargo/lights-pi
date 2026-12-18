# Pre-show check and show snapshots

Two things for before the doors open (#143): know the rig works, and be able
to get back to exactly this show if something gets changed or broken during
the run. Both are at the top of the **Check** tab, and on the API and
MCP.

## Pre-show check

**Run check** gives one verdict (Ready, Ready with warnings, or Not ready)
and every check behind it:

| Check | Fails when | Warns when |
|---|---|---|
| DMX interface | The ENTTEC isn't found on USB | |
| QLC+ link | Not connected to QLC+ (including QLC+ no longer taking connections, see below), or connected but not answering | |
| Workspace | The workspace file is unreadable or has no fixtures | |
| DMX output | | Nothing sent since the server started |
| DMX read-back | A test level written to an unused channel doesn't come back from QLC+ | It came back slowly (2 s or more), or the channel couldn't be put back |
| Response times | QLC+'s 95th percentile is 2 s or more, the server paused 2 s or more, or 3+ QLC+ checks failed (last 10 min) | 500 ms / 250 ms, or a failed QLC+ check |
| Show data | A cue points at a scene, chase, palette or effect that's gone; a file doesn't parse; fixtures share DMX channels | A group, fixture, palette or effect that's gone where the rest still works; a song that's only a waveform on the Pi |
| Power | Under-voltage or throttling right now | Brown-outs in the last day (with counts for the hour and the day, and the longest), or under-voltage since boot |
| Power supply (Pi 5 only) | | The 27 W (5 A) supply isn't detected, so the USB ports are limited |
| Temperature | 80 °C or more | 70 °C or more |
| Disk space | 97% full | 90% full |
| SD card | The card is mounted read-only, or a small test file can't be saved | Card errors in the kernel log since boot, or saving took a second or more |
| Clock | | Not yet set from the network, or network time is off |
| Services | `qlcplus-web` or `lighting-control` isn't running | `lighting-mcp` is installed but stopped |
| Network | Wi-Fi signal under 25% | Under 45%, or not on Wi-Fi |
| Snapshot | | No snapshot saved, or the show differs from every one of the last five |
| Fixture walk | A fixture was marked as not responding | Not every fixture has been checked |

Power, temperature, services and Wi-Fi are only measured on the Pi; on a
laptop they show as "not measurable" rather than failing. The Network check
also gives the address to open on the iPad.

**Brown-outs** are read from the Pi's kernel log, which notes each one
("Undervoltage detected!" and "Voltage normalised"), so the check can say
"4 brown-outs in the last hour, 39 in the last day (longest 6 s)" instead of
only "since boot". The fix is the supply: the official Raspberry Pi adapter
for your model (5.1 V; 2.5 A for a Pi 3, 3 A for a Pi 4, 5 A for a Pi 5)
and a short cable. Every model gets this check. The hardware side (cable,
UPS, powered hub, the network and a read-only filesystem for show nights) is
in [SHOW_NIGHT_HARDWARE.md](SHOW_NIGHT_HARDWARE.md).

**Power supply on a Pi 5.** A Pi 5 asks its supply what it can deliver. With
anything less than 5 A it runs, but limits its USB ports to 600 mA in total,
which the DMX interface shares. The check reads what the firmware recorded at
boot (`/proc/device-tree/chosen/power/max_current`), and falls back to
`vcgencmd get_config usb_max_current_enable` when that's missing. Setting
`usb_max_current_enable=1` in `config.txt` lifts the USB limit but doesn't
make a small supply bigger, so the check still warns. The line only appears
on a Pi 5.

**QLC+ not taking new connections.** QLC+'s web server can stop accepting
connections while the lights and the control server's open link keep
working; it seems to break after a few dozen connections. Nothing looks
wrong until the control server has to reconnect, and then it can't. So the
server never polls QLC+'s port (a probe every 30 s wedged it within ~15
minutes, #187). It checks its own link every 30 s, and when the link is down
and three reconnects in a row fail, it restarts QLC+ itself, at most once
every ten minutes; the lights blink while the look is put back. The pre-show
check says so while it's happening. `QLC_AUTO_RESTART=0` turns the restart
off, `QLC_WATCHDOG=0` the whole check.

Some tiles open a deeper test right below them (click or tap the tile; the
▾ marks them). These were the separate Self-test panel until it was folded
into the pre-show check. Response times, show data and the SD card, clock
and snapshot checks fill their tiles from the pre-show check itself, and run
their own panel's test when the tile is opened (again only after a minute,
or with the panel's button). Switching to the Check tab re-runs the pre-show
check and its other panels only when their last run is more than a minute
old; **Run check** always runs it. **DMX read-back, response times and show
data**:

- **DMX read-back** writes two levels to the highest channel of universe 1
  that no fixture uses (512 on this rig), reads QLC+'s output back after
  each, then puts the channel back. Nothing on stage moves. It proves the
  control server → QLC+ → universe path, but can't see past QLC+: the DMX
  interface line (USB) and the fixture walk cover the ENTTEC, the cable and
  the fixtures. A wrong value means something else is driving that channel
  or QLC+ isn't taking commands.
- **Response times:** every 15 s the server times one QLC+ round trip, and
  every second it notes how late a 1 s timer fired. A late timer means the
  web server was blocked, which is how the 2026-11-20 freeze (every QLC+ call
  timing out while the link still looked connected) would show before it
  takes the show down. The panel shows the median and 95th percentile for
  QLC+, the longest pause, and failures over the last 10 minutes; **Test
  now** adds five QLC+ round trips.
- **Show data** reads every saved file as text (it never moves an unreadable
  one aside the way loading does) and checks each reference: timeline cues,
  cue stack looks and effects, palette and effect scopes, groups, and the
  workspace's DMX addresses. It also lists files that were found unreadable
  earlier and moved aside (`*.corrupt-*` in `~/.qlcplus`), and, as
  information only, fixtures not placed on the Stage plan.

Three more tiles open a deeper test (SD card, Clock and Snapshot share one):

- **SD card, clock and snapshot.** The card check looks for card and
  filesystem errors in the kernel log since boot, checks `/` isn't mounted
  read-only (the kernel does that after card errors), and writes, reads
  back and deletes a 4 KB file in `~/.qlcplus`. The clock check reads
  `timedatectl`: without a clock battery (a Pi 3 or 4 has none),  until it reaches the
  internet after a cold boot, log and snapshot times are wrong. The
  snapshot check compares the show's files, byte for byte, with the five
  newest snapshots. After a restore, the show matches the restored snapshot
  even though the automatic one made before the restore is newer.
- **Version** shows what `scripts/deploy.sh` last put on the Pi (it writes
  `control-server/.deployed.json`: `git describe`, commit, branch, time),
  and the browser compares it with the latest GitHub release. The Pi never
  goes to the internet for this. The browser keeps GitHub's answer for an
  hour in that tab (GitHub allows 60 lookups an hour per address); the
  panel's **Check** asks again. Set `RELEASES_REPO` in `.env` for a fork,
  or to empty to skip the lookup. Uncommitted changes or a branch other
  than main show as a warning.
- **This device** runs only in the browser: whether it can keep the screen
  on, start audio (the virtual rig's song), draw 3D, connect to the live
  event stream, and how long the Pi takes to answer five requests. Run it
  on the iPad you'll use for the show. The screen wake lock needs HTTPS
  (the Tailscale `https://` address) and a tap; without it, show mode uses
  a silent video instead.

**Fixture walk:** press **Flash** on a fixture (it pulses, then goes back to
its level), look at the stage, and mark **Works** or **Doesn't**. Results
are kept until the server restarts or you press **Start again**.

## Show snapshots

A snapshot is one `.zip` holding the whole show:

- the QLC+ workspace (fixtures, scenes, chases),
- cue lists and cue stacks,
- fixture groups,
- MIDI bindings and OSC settings,
- the stage plan and its floor-plan image,
- audio chases, palettes and effects,
- rehearsal marks and the timelines' waveforms.

**Songs are not inside a snapshot** (one can be 100 MB, and a snapshot is kept
small enough to download and upload). The snapshot records each stored
song's name, size and checksum instead, and the device keeps every song a
saved snapshot recorded: replacing a timeline's song, or deleting the
timeline, leaves the old file in place while a snapshot still names it, and
deletes it with the last such snapshot. A restore puts each timeline's saved
song back when it is on this device (found by its checksum), and its answer
names any timeline whose song is still missing or different; attach the
right song again before running it. Show mode settings, the grand master and
the audio-react settings belong to the device and stay as they are.

**Songs** on a snapshot row downloads it together with its songs, to move
the show to another device; **Import with songs** on the other device adds
the snapshot to its list and the songs to its library (streamed, so it isn't
held to the 40 MB upload limit; `SHOW_IMPORT_MAX_MB`, 2048 by default). Each
song's checksum is checked on the way in. `./lightsctl.sh backup` and the
timer backup include the songs too.

The pre-show check has a **Songs** line when a timeline has a stored song:
it warns when that song isn't on the device, or isn't the one recorded in
the snapshot the show matches.

**Save snapshot** stores one on the Pi (in `~/.qlcplus/snapshots/`), named
and timestamped. **Restore** asks first, then:

1. saves the current show as an automatic "Before restoring …" snapshot,
   so a restore can be undone (the last 10 automatic ones are kept);
2. stops any cue stack or cue list that's running;
3. writes every piece back; anything the snapshot doesn't have is cleared,
   so the result is exactly the saved show (a snapshot from before rehearsal
   marks and waveforms were included leaves those as they are);
4. restarts QLC+ so it loads the restored workspace. Give it a few seconds.

**Download** keeps a copy off the Pi; **Upload** adds one from another Pi
or a backup (up to 40 MB). Uploads are checked: only the known pieces are
read from the zip, JSON must parse and the workspace must be a QLC+ file.

Snapshots don't include secrets (`.env`), chat history or the Pi's own
settings (Wi-Fi, services). For full-device backups, see the nightly backup
job (`./lightsctl.sh backup`).
