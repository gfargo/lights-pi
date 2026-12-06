# Roadmap

GitHub issues are the live backlog: <https://github.com/gfargo/lights-pi/issues>.
This page summarises what has shipped and what is still open. Release
details are on the [releases page](https://github.com/gfargo/lights-pi/releases).

## Shipped

| Area | Since |
|---|---|
| Auto-load default workspace, AI scene generation (CLI), fixture groups, `.qxf`-aware channels | v1.x |
| Web control UI, chases, cue lists, agentic chat, MCP server | v2.x up to v2.11 |
| Mobile layout and installable PWA, pytest + CI | v2.12 |
| Visual identity (CSS tokens) | v2.13 |
| Ruff in CI, dependency refresh | v2.14.0 |
| SSE event stream (#10), server-side chat history (#32), integration tests | v2.14.1 |
| Shared-password auth (#25), tap-tempo and nightly-backup fixes | v2.14.2 |
| MIDI and OSC backends, cue-list preview/waveform, stage-layout storage | v2.15.0 |
| Multi-workspace switching, HTTPS over Tailscale, gunicorn + eventlet | v2.16.0 |
| Self-healing QLC+ link and `/healthz` link health | v2.16.2 |
| Per-install branding, thumb-first phone UI | v2.17.0 |
| Gzip responses, audio-reactivity guide | v2.17.2 |
| Stage tab (#36): room plan in live colour, select, make group | v2.18.0 |
| Stage: aim scene commands at picked fixtures, aim arrows, floor-plan image, PNG export | v2.18.1 |
| OSC panel, feedback to the sender, TouchOSC button handling, setup guide (#27) | v2.18.1 |
| Audio: flash that fades back, kick/snare, colour follows loudness, MCP tools (#12) | v2.18.1 |
| Integration tests: every route smoke-tested, every MCP tool checked against Flask (#24) | v2.18.1 |
| Cue list timeline editor: drag to re-time, scrub to preview, waveform, live playhead (#29) | v2.19.0 |
| Audio: bands to fixtures (spectrum), bass/mids/highs on their own fixtures (#12) | v2.19.0 |
| Floor-plan uploads up to 8 MB, `deploy.sh` updates the MCP server | v2.19.0 |
| MIDI tab: devices, live values, learn-to-bind, master and blackout (#26) | v2.20.0 |
| Cue stacks: numbered cues fired with GO, fades, follows, record; MIDI/OSC/MCP triggers (#140) | v2.20.0 |
| Show mode: a locked iPad page with GO, Blackout, a disconnect banner and keep-awake (#141) | v2.21.0 |
| Pre-show check and one-step show snapshots (#143) | v2.21.0 |
| Cue lists: pause, resume, start from any point, follow an external OSC clock (#142) | v2.21.0 |
| Palettes: named colour, intensity and full-look presets cues refer to (#145) | v2.21.0 |
| Effects: dimmer wave/pulse, rainbow, two-colour fade on top of the look (#146) | v2.21.0 |
| Scene crossfades; save or update scenes from the rig; blind console | v2.22.0 |
| Cue list timelines: fades, palette and effect cues; show mode for cue lists | v2.22.0 |
| Effects in the cue stack editor, editing saved effects, copying cues | v2.22.0 |
| Resume the show after a restart; Blackout survives a reboot | v2.23.0 |
| Brown-out log in the pre-show check; QLC+ web watchdog (#144, software half) | v2.23.0 |
| Audit fixes: complete blackout, QLC+ reply queue, atomic saves, show mode fixes (#161–#170) | v2.24.0 |
| Password mode for MCP and chat, MCP error messages, chat cue stack tools (#171–#174) | v2.24.0 |
| Safe install scripts and deploy checks, CI and test gaps, main-app UI fixes (#175–#181) | v2.24.0 |
| QLC+ watchdog checks its own link instead of polling QLC+ (#187) | v2.24.1 |
| Per-device login lockout behind Tailscale HTTPS; "/" refused in names (#190) | v2.24.2 |
| Show tab: cue stacks first, scene picker, drag reorder, timeline → stack (#198) | v2.25.0 |
| Virtual rig preview in 2D and 3D, with the song, live look and cue stacks (#202, #206, #207, #209) | v2.25.0 |
| Suggested cues from a song's drops, builds and hits (#200, #208, #210) | v2.25.0 |
| Colour cycle effect, random per fixture; MCP effect tools (#199) | v2.25.0 |
| Chat uses the MCP tool catalog, with a Chat tools setting (#201, #214) | v2.26.0 |
| Lighter Show tab polling; suggest-cues count, Song button, cue re-sort (#212, #213) | v2.26.0 |
| Self-test: DMX read-back, response times, show data integrity (#217) | v2.27.0 |
| Self-test: SD card, clock, snapshot, version and this-device checks (#219) | v2.28.0 |
| Group list and group targeting read the active workspace's groups (#220) | v2.28.0 |

## Open

- [#144 Power and network reliability](https://github.com/gfargo/lights-pi/issues/144): the studio Pi 3 still browns out (about 40 a day) and runs warm. The software half shipped in v2.23.0; the power supply and cooling remain.

Built and tested in software, still to be tried on the real rig ([RIG_RUN_SHEET.md](RIG_RUN_SHEET.md) does it in one sitting):

- Show mode, the pre-show check, palettes and effects, through a full-length show from the iPad.
- MIDI with a real controller, QLab cues over OSC, and audio reactivity with a real microphone. (#26, #27 and #12 are closed; their work shipped.)
- The generated TouchOSC layout isn't merged yet. [PR #131](https://github.com/gfargo/lights-pi/pull/131) has been checked in TouchOSC on a Mac; it still needs a run on the iPad with the Pi.
- A fresh install from a blank SD card with the v2.24.4 setup: [FRESH_INSTALL_TEST.md](FRESH_INSTALL_TEST.md).
- The virtual rig preview ([VIRTUAL_RIG_PREVIEW.md](VIRTUAL_RIG_PREVIEW.md)): check that its colours match the real fixtures for a few scenes, and that the 3D view runs smoothly on the iPad.
- Suggested cues from the audio ([AUDIO_CUE_SUGGESTIONS.md](AUDIO_CUE_SUGGESTIONS.md)) on real songs: tested on synthetic tracks and the mock rig only.
- Chat with the v2.26.0 tool catalog, through a real conversation with Anthropic or OpenAI: the longer tool descriptions have only been tested without a provider.

New ideas go to GitHub issues rather than this file.
