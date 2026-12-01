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

## Open

Several open issues have their backend shipped and are waiting on UI work
that needs hands-on review with real hardware:

- [#26 MIDI controller input](https://github.com/gfargo/lights-pi/issues/26): the MIDI tab is built and tested with a virtual controller; it needs a check with a real one.
- [#27 OSC](https://github.com/gfargo/lights-pi/issues/27): the generated TouchOSC layout ([PR #131](https://github.com/gfargo/lights-pi/pull/131)) needs a check on a real tablet, and a QLab cue check.
- [#12 Audio reactivity](https://github.com/gfargo/lights-pi/issues/12): every mode is built; it needs a check with a real microphone.

Running a full-length show from the iPad:

- [#144 Power and network reliability](https://github.com/gfargo/lights-pi/issues/144): the studio Pi 3 still browns out (about 40 a day) and runs warm; the software half shipped in v2.23.0, the power supply and cooling remain.
- Show mode, the pre-show check, palettes and effects need a run on the real rig and the iPad.

New ideas go to GitHub issues rather than this file.
