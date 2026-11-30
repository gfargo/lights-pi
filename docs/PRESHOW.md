# Pre-show check and show snapshots

Two things for before the doors open (#143): know the rig works, and be able
to get back to exactly this show if something gets changed or broken during
the run. Both are at the top of the **Diagnostics** tab, and on the API and
MCP.

## Pre-show check

**Run check** gives one verdict (Ready, Ready with warnings, or Not ready)
and every check behind it:

| Check | Fails when | Warns when |
|---|---|---|
| DMX interface | The ENTTEC isn't found on USB | |
| QLC+ link | Not connected to QLC+, or connected but not answering | |
| Workspace | The workspace file is unreadable or has no fixtures | |
| DMX output | | Nothing sent since the server started |
| Power | Under-voltage or throttling right now | Under-voltage at some point since boot |
| Temperature | 80 °C or more | 70 °C or more |
| Disk space | 97% full | 90% full |
| Services | `qlcplus-web` or `lighting-control` isn't running | `lighting-mcp` is installed but stopped |
| Network | Wi-Fi signal under 25% | Under 45%, or not on Wi-Fi |
| Fixture walk | A fixture was marked as not responding | Not every fixture has been checked |

Power, temperature, services and Wi-Fi are only measured on the Pi; on a
laptop they show as "not measurable" rather than failing. The Network check
also gives the address to open on the iPad.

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
- audio chases, palettes and effects.

**Save snapshot** stores one on the Pi (in `~/.qlcplus/snapshots/`), named
and timestamped. **Restore** asks first, then:

1. saves the current show as an automatic "Before restoring …" snapshot,
   so a restore can be undone (the last 10 automatic ones are kept);
2. stops any cue stack or cue list that's running;
3. writes every piece back; anything the snapshot doesn't have is cleared,
   so the result is exactly the saved show;
4. restarts QLC+ so it loads the restored workspace. Give it a few seconds.

**Download** keeps a copy off the Pi; **Upload** adds one from another Pi
or a backup (up to 40 MB). Uploads are checked: only the known pieces are
read from the zip, JSON must parse and the workspace must be a QLC+ file.

Snapshots don't include secrets (`.env`), chat history or the Pi's own
settings (Wi-Fi, services). For full-device backups, see the nightly backup
job (`./lightsctl.sh backup`).
