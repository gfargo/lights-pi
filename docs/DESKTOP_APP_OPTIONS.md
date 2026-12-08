# Lights Pi as a desktop app: options and recommendation

Research only, written 2026-12-06 against v2.35.4. Nothing here is decided or
built. It answers three questions: how to package Lights Pi for macOS and
Windows (and maybe Linux), whether to attach to the user's QLC+ or bundle it,
and how to split the code and the product. Facts from outside the repo are
cited in [Sources](#sources). Anything marked **unverified** still needs a
check before we rely on it.

---

## Executive summary

**Recommendation.**

1. **Packaging: a Tauri v2 shell around a frozen Python sidecar.** Freeze the
   control server and the MCP server with PyInstaller (one onedir bundle, two
   entry points). Tauri gives us a tray icon, a window, a signed updater and
   sidecar supervision for a few MB. The window loads the same
   `http://localhost:<port>/` page that phones and iPads already use. Electron
   is the fallback if WebKit webviews give us trouble with the microphone or
   WebGL. A tray icon plus the system browser is the cheapest way to test
   demand, but it has no updater, and we release too often to go without one.
2. **QLC+: attach first, then offer a managed mode.** Version one connects to
   the QLC+ the user already runs on port 9999. Lights then pushes its own
   workspace into that QLC+ over QLC+'s `/loadProject` HTTP endpoint, so it
   never needs to restart QLC+. Version two adds a managed mode: it installs
   the official QLC+ build at a pinned version, then starts and supervises
   it. We describe the app as running on top of QLC+ and never use QLC+ as a
   product name. Repacking QLC+ inside our own installer comes last, if ever.
   It brings Qt LGPL notices, FTDI's proprietary D2XX on Windows, and four
   builds per QLC+ release.
3. **Structure: one repo, with real seams inside it.** Don't split into
   several repos. The UI, the API and the MCP catalog change together in
   almost every PR, and `mcp_tools.py` is generated from
   `mcp-server/server.py`. The work that unlocks a desktop build is a **host
   layer**: one module that owns "restart QLC+", "system health", "logs",
   "where data lives" and "where fixtures live", with Pi, Desktop and Mock
   implementations. Today these are about 50 `IS_LOCAL` / `systemctl` /
   `vcgencmd` / `nmcli` branches spread through `app.py`. Moving folders
   (`core/`, `ui/`, `dist/pi/`, `dist/desktop/`) is a separate, later step
   with no logic changes in it.
4. **Name: one umbrella product with editions.** For example "<Name> for
   Raspberry Pi" (which keeps "Lights Pi" as its everyday name) and "<Name>
   Desktop". Candidates and how to check them are under
   [Naming](#naming).

**What it costs.** About 7 to 10 focused weeks to a signed macOS beta in
attach mode, plus 3 to 5 more for Windows and managed QLC+. The phases are in
the [phased plan](#phased-plan). Phase 1 is refactoring behind existing
tests. The riskiest change, running without eventlet, sits behind a run-mode
flag, and the Pi keeps eventlet until the new mode has run a rehearsal.

**The three things most likely to bite:**

- **eventlet.** gunicorn does not run on Windows. eventlet itself is in
  maintenance mode and tells new users to move to asyncio or threads. The QLC+
  bridge in `app.py` is written around eventlet's hub (`_call_on_hub`,
  `eventlet.tpool`). A desktop build needs a non-eventlet run mode, and so
  will the Pi eventually.
- **Port 5000 on macOS.** On macOS since Monterey, AirPlay Receiver listens on
  5000 (and 7000), so the desktop build must choose its port
  (**unverified on the current macOS**, but well known).
- **Native wheels.** aubio 0.4.9 has no wheels on PyPI for any platform. It
  is an sdist from 2019, so we must build and vendor our own. python-rtmidi
  1.5.8 has macOS arm64 and Windows x64 wheels up to Python 3.12 only.

---

## What the code does today (why this isn't just "wrap the web page")

The desktop question turns on three facts about the current server:

1. **We own the workspace file, and QLC+ has to reload it.** The control
   server reads and writes the `.qxw` on disk (`WORKSPACE_PATH`, default
   `~/.qlcplus/default.qxw`, atomic writes under `_WORKSPACE_LOCK`). Most
   playback writes channel values over the WebSocket: scenes through
   `apply_existing_scene_live`, cue stack fades and effects through Python
   tasks on the QLC+ loop. So most edits don't need QLC+ to reload. But
   switching workspaces, restoring a snapshot and applying the even grand
   master all call `_restart_qlc()`, which runs `sudo systemctl restart
   qlcplus-web.service`. Fixed-tempo chases run inside QLC+ through
   `setFunctionStatus`, so QLC+ must have the current workspace loaded.
2. **It assumes it's on the same Linux host as QLC+.** `IS_LOCAL`
   (`_is_local()`, app.py:691) gates about 30 code paths. When it is false,
   workspace operations return 503 ("workspace ops require local mode").
   Fixture definitions come from `/usr/share/qlcplus/fixtures` and
   `~/.qlcplus/fixtures`. Every data file lives in `~/.qlcplus/`.
3. **AI scene generation shells out to bash.** `generate-scene`,
   `group-scene`, `group-template` and `generate-from-template` run
   `lightsctl.sh`, which calls `scripts/lib/ai_scene.sh` (curl, jq, python3,
   xmllint). `init_runtime()` exits if `lightsctl.sh` is missing. That blocks
   Windows outright and is fragile on macOS.

The rest is portable. That covers the QLC+ link, the show engine (cue lists,
cue stacks, effects, palettes, fades), the virtual rig, audio react through
sounddevice, MIDI through rtmidi, OSC through python-osc, chat, and the MCP
server, which is FastMCP on uvicorn. DMX never touches our code. QLC+ owns
the ENTTEC, and our only USB code is the `lsusb` diagnostic.

---

## 1. How to package it

### The four options

| | **Tauri v2 + Python sidecar** | **Electron + Python sidecar** | **pywebview (Python-native)** | **Tray app + system browser** |
|---|---|---|---|---|
| **What the user sees** | Native window and tray. The window is the OS webview on `localhost:<port>` | Chromium window and tray | Native window; Python owns the main thread | Menu-bar/tray icon; UI opens in their default browser |
| **How our servers run** | Frozen PyInstaller onedir sidecar(s), started through `bundle.externalBin` and the shell plugin. Each binary is named per target triple | Frozen sidecar shipped as `extraResources` and spawned from the main process (standard pattern; **unverified** against current electron-builder docs) | In-process: Flask on a thread, webview on the main thread. MCP still needs its own process (uvicorn/asyncio vs our server's runtime) | Frozen app: the tray (pystray/rumps) on the main thread starts the servers in `setup`. MCP as a child process |
| **Embedded interpreter?** | No, frozen binary | No, frozen binary | Yes, the whole app is the frozen interpreter | Yes, same |
| **Shell size** | Hello world about 3 MB (third-party figure) | Hello world 60 to 120 MB installer (third-party figures disagree) | A few MB on top of Python | Tiny |
| **Total size (estimate)** | Python, numpy, aubio and deps dominate everywhere: roughly 80 to 150 MB onedir. **Measure in the Phase 0 spike** | Add about 100 MB to the Tauri figure | About the same as Tauri | About the same as Tauri |
| **macOS signing and notarisation** | Tauri signs and notarises the app. The sidecar must be signed inside the bundle with hardened runtime and the mic entitlement | electron-builder signs and notarises. Same sidecar caveat. Squirrel.Mac needs a signed app for updates to work | py2app or PyInstaller `--codesign-identity` + `--osx-entitlements-file`. Use onedir: onefile breaks when signed and notarised | Briefcase signs and notarises by default, and sets the mic entitlement with `permission.microphone` |
| **Windows signing** | Any Authenticode cert (see [signing](#code-signing-and-notarisation)) | Same | Same; Briefcase supports cert-store signing | Same |
| **Auto-update** | Built-in updater plugin. Signatures are mandatory (Ed25519 keypair). Static `latest.json` on GitHub Releases, which Tauri Action generates | electron-updater: DMG/NSIS/AppImage, mature. update.electronjs.org needs a public repo | None. Build our own or use Sparkle/WinSparkle | None. Build our own "a new version is out" check |
| **USB / DMX** | Through QLC+, so none of our code touches it | Same | Same | Same |
| **Mic for audio react** (server side, sounddevice) | The sidecar opens the mic, so macOS TCC attributes it to the responsible app. Put `NSMicrophoneUsageDescription` and `com.apple.security.device.audio-input` on the Tauri app. **Test it**: a Python child of a Swift parent did not inherit grants in one Apple forum thread | Same question | Simpler: one process asks for the mic | Same as pywebview |
| **Mic in the page** (song analysis, Suggest cues) | WKWebView needs a UI delegate and the usage string, and getUserMedia has failed silently without one. WebView2 has its own prompt. WebKitGTK denies silently without a handler | Chromium, same as Chrome today | Same WKWebView/WebView2/WebKitGTK caveats as Tauri | Real browser, same as today; `localhost` is a secure context |
| **WebGL (three.js virtual rig)** | Should work in WKWebView and WebView2. WebKitGTK is the weak spot (**unverified**) | Works | Same as Tauri | Works |
| **MIDI and OSC** | Sidecar, same code as the Pi | Same | Same | Same |
| **Fits a single-file, no-build UI?** | Yes. The window loads our URL; no front-end build. The shell is a little Rust config plus maybe 100 lines of JS/Rust | Yes. The main process is about 150 lines of JS | Yes, all Python | Yes, all Python |
| **New toolchains** | Rust plus Tauri CLI in CI | Node plus electron-builder | None new | None new |
| **Effort to a signed macOS beta** | Medium | Medium | Low to medium | Low |

### What each option is good for

- **Tauri** gives the best size and update story. Its catch is the webview.
  WKWebView is the same engine as iPad Safari, which we already support
  (Show mode is built for iPads), so macOS risk is low. On Windows, WebView2
  is Chromium. Linux WebKitGTK is the only real unknown, and Linux desktop
  can wait.
- **Electron** behaves exactly like Chrome, the browser the desktop editor is
  mostly tested in. It costs about 100 MB per download and a Node toolchain.
  Pick it if the Phase 2 spike finds WKWebView or WebView2 problems with
  getUserMedia or the three.js view.
- **pywebview** keeps everything in Python, but it has no updater and the
  same webview caveats as Tauri. It saves the least where it matters most:
  signing, updating and supervising child processes.
- **Tray plus system browser** is the right shape for a server, and in a
  sense Lights *is* a server: phones and iPads on the same network are first-
  class clients. Its weakness is distribution. With no updater, every user
  stays on whatever they downloaded, and at our release pace (v2.31 to v2.35
  in about a week) that matters.

### Running our two Python servers on a desktop

| Today (Pi) | Desktop |
|---|---|
| `gunicorn -k eventlet -w 1` + `post_worker_init → init_runtime()` | gunicorn imports `fcntl` and does not run on Windows. Needs its own entry point: `lights-server --port N --data-dir D` |
| eventlet monkey-patching, `_call_on_hub`, `eventlet.tpool` in the QLC+ bridge | eventlet is in maintenance and "discouraging new users". It recommends asyncio, or threads as an alternative. Whether eventlet's WSGI server runs on Windows is **unverified**. Plan a **threading run mode**: Flask-SocketIO `async_mode="threading"` with simple-websocket, which its docs list as a deployment option. For one desktop user that is enough load. Keep eventlet on the Pi until the threading mode has run a rehearsal |
| MCP: `uvicorn` on 5001, its own venv and unit | Same code, frozen as the second entry point of the same bundle (`lights-server mcp`). It shares numpy/Python with the control server, so the download stays small |
| `MOCK_DMX=1` for development | Becomes the desktop's "no QLC+ found" demo mode, which is good for first-run |

The threading mode is the single biggest technical item in this plan. The
bridge comments in `app.py` and `tests/_eventlet_stress.py` exist because
mixing a real OS thread (the asyncio loop) with eventlet's hub caused real
outages (PR #117). Under plain threads that whole class of bug goes away, but
every `_call_on_hub` call site needs a review. The stress test should gain a
`threading` scenario.

### Platform details that apply whichever shell we pick

- **Ports.** Don't default to 5000 on macOS: AirPlay Receiver holds it. Pick a
  free port at start-up and let the shell pass it to the window. Keep MCP on a
  fixed, configurable port, since clients save the URL.
- **Binding.** A laptop on venue Wi-Fi is not a studio LAN behind Tailscale.
  Default to `127.0.0.1`. Add a setting, "Let phones and tablets on this
  network connect", that binds to all interfaces and requires
  `LIGHTS_PASSWORD` (auth already exists, issue #25).
- **macOS Local Network privacy (macOS 15+).** Receiving OSC from the LAN and
  serving phones will trigger the Local Network prompt. Reports show the
  prompt behaves inconsistently. Whether `localhost` is exempt is
  **unverified**, so test the QLC+ link on 127.0.0.1 and OSC on the LAN on a
  clean macOS 15 machine.
- **Windows Firewall** will prompt the first time the server listens on a
  non-loopback interface. That's another reason to default to loopback.
- **MIDI on Windows.** QLC+ can open MIDI ports too, and classic WinMM MIDI
  ports allow only one client. If QLC+ holds the controller, our rtmidi can't
  open it. The MIDI tab already marks QLC+'s own port, and the desktop
  version should explain this conflict. (Long-known WinMM behaviour; check
  whether Windows MIDI Services changes it on Windows 11.)
- **Data and fixtures.** Replace `Path.home() / ".qlcplus"` with a
  platform data dir (`platformdirs`: `~/Library/Application Support/<App>`,
  `%APPDATA%\<App>`). Find QLC+'s fixture folders per platform: inside the
  `.app` bundle on macOS, the install directory on Windows, and the user
  fixtures folder. Exact paths are **unverified**, so find them in Phase 0.
- **Secrets.** On the Pi, AI keys live in `~/control-server/.env`. On a
  desktop they belong in a Settings field, stored in the OS keychain, not in
  a dotfile.
- **Wheels.** Build aubio wheels in CI for macOS arm64 and x86_64 and Windows
  x64 (it pins numpy below 2), or replace aubio's onset and tempo detection.
  Either pin the desktop build to Python 3.12, which has rtmidi wheels, or
  build rtmidi too. sounddevice ships PortAudio inside its macOS and Windows
  wheels, so it needs no work.

### Code signing and notarisation

- **macOS:** an Apple Developer Program membership (annual fee; $99 is the
  long-standing price, **unverified** today). Use a Developer ID Application
  cert, hardened runtime, `notarytool`, then staple. Sign every Mach-O in the
  PyInstaller onedir. Don't UPX them (UPX breaks codesign). Entitlements:
  `audio-input`, and probably `allow-unsigned-executable-memory` /
  `disable-library-validation` for numpy and aubio; Briefcase adds the
  latter two by default, which suggests they are needed.
- **Windows:** since June 2023, publicly trusted code-signing keys must live
  on hardware or in a cloud HSM. The options:
  - **Azure Artifact Signing** (formerly Trusted Signing). It is the cheapest
    route and avoids hardware tokens, but individuals are eligible **only in
    the US and Canada**. It needs a paid Azure subscription and a government
    ID with a face check. Pricing has Basic and Premium tiers; the dollar
    figure didn't render on Microsoft's page, so it is **unverified**.
  - An OV/EV certificate from a CA on a token or in the CA's cloud.
  - Unsigned. SmartScreen then warns until the file builds reputation, and
    every release resets the hash.
- **Antivirus false positives** with PyInstaller on Windows are common but
  vary. Signing helps. The fix is to report the file to the vendor, and a new
  build means a new report.

---

## 2. Attach or bundle QLC+

### What QLC+ gives us to work with

- **Licence:** Apache 2.0 (`COPYING` at the repo root; there is no `NOTICE`
  file). To redistribute it we include the licence text, keep its notices and
  mark any changes. No source offer is needed for QLC+'s own code. Section 6
  grants no trademark rights beyond "reasonable and customary use in
  describing the origin of the Work". So "runs on QLC+" and "works with
  QLC+" are fine; a product called "QLC+ Something" or using the QLC+ logo is
  not.
- **What the official builds bundle:**
  - Qt 6 (LGPL: notices, dynamic linking).
  - libsndfile, libusb and libftdi (LGPL).
  - On Windows, **FTDI's proprietary D2XX** library, which has its own
    redistribution terms (**unverified**).
  - libmad (GPL) was disabled in March 2025, between 4.14.1 and 4.14.2, and
    the build uses KissFFT (BSD) rather than FFTW. So the current recipes
    show no GPL parts. Confirm that against the shipped binaries (`otool
    -L`, a DLL list) before redistributing them.
- **Versions** (from GitHub releases):
  - **5.3.1** (2026-11-05) is current stable. QLC+ 5 went stable with 5.0.0 in
    November 2025.
  - **4.14.4** (2026-03-15) is the last 4.x, and it's what the Pi runs.
- **Downloads** (qlcplus.org, no login, donation optional):
  - Windows: `.exe` installer, looks like 64-bit only.
  - macOS 12+: separate arm64 and x86_64 `.dmg`, no universal build. CI can
    sign and notarise them; whether the published dmgs *are* notarised is
    **unverified** (run `spctl` on a download).
  - Linux: `.deb` and AppImage (v5).
- **Headless:** v4 has `--nogui` (needs `--nowm`), `--web`, `--web-port`,
  `--open` and `--operate`. In v5's `qmlui/main.cpp` there is `--web`,
  `--web-port` and `--open` but **no `--nogui`/`--operate`** (from a grep,
  **unverified**). The maintainer's headless Pi recipe uses Qt's
  `-platform offscreen`, which might work on macOS and Windows; **untested**.
  On a desktop, expect QLC+ to run with a window, probably minimised.
- **Web API in v5:** the same `/qlcplusWS` WebSocket and the same `QLC+API|`
  commands (`getChannelsValues`, `setFunctionStatus` and the rest).
- **Reply format:** `getChannelsValues` gained a fourth field per channel (an
  override flag) in **4.14.4 and 5.2.0+**, not 4.14.2. 4.14.1 to 4.14.3 and
  5.0.0 to 5.1.0 send three fields. PR #194 made our parser accept both, so
  every supported version works.
- **The connection wedge:** 4.14.1 stops accepting connections after its 30th,
  because `addPendingConnection` is never drained. Commit `371deebde4`
  (2025-05-03) fixed it, and **4.14.2** was the first release with the fix.
  We should refuse 4.14.1 or warn loudly about it.
- **Remote project load:** `POST /loadProject` (multipart form, needs the
  super-admin level when `--web-auth` is on) loads a workspace into a
  running QLC+ **without a restart**. This is what makes attach mode
  workable. There is no WebSocket reload command. The exact multipart field
  name is **unverified**; read `extractProjectXml` in
  `webaccess/src/webaccessbase.cpp`.
- **DMX on desktop:**
  - macOS: QLC+ uses libftdi/libusb and needs no driver, but Apple's
    `AppleUSBFTDI` driver can claim the ENTTEC first. QLC+ and ENTTEC both
    document `kextunload`; a report says it fails on the newest macOS
    (**unverified**).
  - Windows: QLC+ uses FTDI D2XX, which Windows Update usually installs on
    first plug-in. Don't install the VCP driver.
  - Either way it's QLC+'s problem, but our first-run check should link to
    their docs.
- **Precedent:** several projects drive QLC+ over its Web API: an MQTT
  bridge, a StreamDeck/Twitch extension, openHAB rules, and WLED lists QLC+
  as compatible. We found **no product that ships QLC+ inside its own
  installer.**

### The options

| | **Attach** (user runs QLC+) | **Managed** (we install and run the official QLC+) | **Bundled** (QLC+ inside our installer) |
|---|---|---|---|
| User installs | QLC+ and Lights | Lights; it fetches QLC+ (pinned version and checksum) on first run, or points to the installer | One thing |
| Who opens the workspace | We push ours through `/loadProject` on connect and on each switch | We start QLC+ with `--open <our.qxw> --web --web-port <p>` | Same as managed |
| Workspace switch / snapshot restore / even GM | `/loadProject` (no restart) | Kill and respawn the child, or `/loadProject` | Same as managed |
| Watchdog / wedge recovery | Can only detect and tell the user (we don't own the process) | Restart the child, as `qlc_watchdog.py` does with systemd today | Same |
| Which QLC+ version | Whatever they have: must handle 4.14.x and 5.x and refuse 4.14.1 | One we tested | One we tested |
| Conflicts | They may have another show open, or web access off (`--web` is opt-in) | Port 9999 taken by their own QLC+: detect and offer attach | Same |
| Licence duties | None | None if we download from qlcplus.org; ask the maintainer first, since it's their bandwidth | Apache notices, Qt LGPL notices, FTDI D2XX terms on Windows, four binaries per release |
| Effort | Low | Medium | High, and it grows with every release |

### Recommendation

**Attach first, managed second, bundled only if users ask for it.**

Attach is the smallest change to today's design. Our server already talks to
a QLC+ it didn't start, through `QLC_HOST`/`QLC_PORT`. The new pieces are:

- a `/loadProject` client;
- a "QLC+ isn't running / web access is off" first-run screen ("Start QLC+
  with *Web access* enabled");
- a version check.

It also fits the person most likely to download this: someone who already
runs QLC+ and wants a better front end. It means accepting one rule: **Lights
owns the workspace.** Lights edits the copy in its own data dir and loads it
into QLC+. If someone patches fixtures in the QLC+ GUI, they re-import into
Lights. Write that rule into the UI.

Managed mode then serves the "I just want lights" user. It's also the only
way to get the Pi's self-healing on a desktop (watchdog restarts and the look
put back).

### Gating the Pi-only code

Make a **host layer** (`host.py`, or a `host/` package) with one object per
platform. Then no route checks `IS_LOCAL` or runs `systemctl` directly:

| Capability | Pi | Desktop (attach) | Desktop (managed) | Mock |
|---|---|---|---|---|
| `restart_qlc()` | `sudo systemctl restart qlcplus-web` | `/loadProject` (or "please restart QLC+") | respawn child | no-op |
| `qlc_started_at()` (even-master pending) | `systemctl show` | load time we recorded | spawn time | none |
| `system_info()` | /proc, /sys thermal, `vcgencmd get_throttled`, lsusb, boot history | CPU/memory/disk via `psutil`; no throttle/SD | same | stub |
| `logs(service)` | `journalctl -u` | our own rotating log file | ours + QLC+ stdout | none |
| `system_checks()` | SD card kernel log, read-only root, `timedatectl` | disk free and clock only | same | stub |
| `preshow_facts()` | power, Wi-Fi via `nmcli`, temperature | omit the power and Wi-Fi tiles | same | stub |
| `rf_scan()` | 2.4 GHz survey | off (not available) | off | off |
| `version()` | `.deployed.json` from deploy.sh | app bundle version | same | git describe |
| `data_dir`, `fixture_dirs` | `~/.qlcplus`, `/usr/share/qlcplus/fixtures` | platform data dir, QLC+'s fixture dirs | same | tests fixtures |
| capabilities in `/api/status` | `{"host": "pi", ...}` | `{"host": "desktop", "rf_scan": false, ...}` | same | mock |

The UI reads the capabilities and hides the Pi health, SD card, Wi-Fi and RF
scan tiles; the Check tab's hint text changes with them. The DMX read-back
probe (`probes.py`) and response-time checks work anywhere, so on a desktop
they become the main pre-show hardware test.

`lightsctl.sh`, `scripts/provisioning`, `scripts/services`, `deploy.sh`, the
Wi-Fi watchdog, Tailscale and the landing page are Pi distribution. They don't
ship on the desktop.

---

## 3. Repo and product structure

### Where the seams are in `app.py` today

`app.py` is 16,075 lines with 173 routes. Twenty-odd modules have already been
pulled out (cue_stack, effects, palettes, preshow, probes, preview_sim,
audio_engine, midi_engine, osc_backend, chat_store and more, about 9,000
lines). They are mostly pure and portable. By banner section, roughly:

| Area | Lines (approx.) | Kind |
|---|---|---|
| Header: logging, event bus, security, config, mock, AI breaker | 1–724 (~720) | Engine/config, with AI and auth mixed in |
| QLC+ WebSocket link and bridge | 725–1,328 (~600) | **Engine core**, eventlet-coupled |
| Look fades, workspace helpers, boot-time look restore | 1,329–2,606 (~1,280) | Engine. `_restart_qlc` here is host-specific |
| Colour temperature, palette, strobe, `execute_lighting_action` | 2,607–4,051 (~1,440) | Engine; scene generation shells to bash |
| Auth, PWA, mock debug, status/command routes | 4,052–5,215 (~1,160) | UI serving + API |
| Groups, workspaces, stage, scenes, identify, blackout, grand master, batch | 5,216–6,729 (~1,510) | Engine + API. Workspace ops are `IS_LOCAL`-gated |
| **Diagnostics: test_dmx, journald logs, system info, RF scan** | 6,730–7,895 (~1,165) | **Mostly Pi-only** (test_dmx is engine) |
| Chases | 7,896–8,894 (~1,000) | Engine |
| Cue lists, playback, rehearsal marks, virtual rig preview | 8,895–11,244 (~2,350) | Engine + API |
| Cue stacks, effects, palettes routes | 11,245–12,885 (~1,640) | Engine + API |
| Pre-show, show resilience, watchdog, probes, **system checks** | 12,886–13,805 (~920) | About half Pi-only |
| Audio react, beat clock, `/api/audio` | 13,806–14,366 (~560) | Engine (server mic) |
| MIDI | 14,367–14,665 (~300) | Engine |
| Chat agent loop, Ask AI on a cue | 14,666–15,664 (~1,000) | AI (portable) |
| OSC adapter, `init_runtime`, `__main__` | 15,665–16,075 (~410) | Engine + runtime |

In short, about **1,800 lines (11%) are Pi or host specific**. About 1,000
are AI, about 1,000 are UI serving and auth, and the remaining ~12,000 are
engine and API. The desktop build needs the host-specific 11% to move behind
the host layer. It doesn't need the rest of `app.py` split up.

Front end: `templates/index.html` is 14,498 lines, plus `show.html`,
`login.html` and twelve pure modules in `static/js/`. The only Pi-specific UI
is the Check tab's Pi health, SD card and RF scan tiles. The UI is already a
client of the REST/SSE API, so it is a separable product as it stands.

### Mono-repo or several repos

**Stay a mono-repo.** The reasons:

- Most feature PRs touch the UI, the API and the MCP catalog together.
  Version-matching three repos would slow the show work for no gain.
- `control-server/mcp_tools.py` is generated from `mcp-server/server.py`;
  codegen across repos is painful.
- CI already tests everything in one run (Python 3.11 to 3.13, node, HTML
  balance).
- There is one maintainer. Separate repos pay off with separate teams or
  separate release cadences, and we have neither.

`lights-pi-www` and the wiki stay separate, as they are now.

**Target layout** (later, see Phase 4):

```
core/                 Python package: engine, QLC+ link, REST/SSE API, AI, host layer
  lights_core/
    app.py            (thinner: blueprints registered here)
    engine/           cue_stack, effects, palettes, fades, chases, cue lists …
    qlc/              WebSocket link + bridge, workspace I/O, /loadProject client
    host/             pi.py, desktop_attach.py, desktop_managed.py, mock.py
    api/              Flask blueprints per area
    ai/               chat loop, cue edit, scene generation (ported off bash)
  tests/
mcp/                  FastMCP server (+ the generator that writes core's mcp_tools.py)
ui/                   index.html, show.html, login.html, static/ (no build step, unchanged)
dist/pi/              lightsctl.sh, scripts/, deploy.sh, systemd units, provisioning
dist/desktop/         Tauri shell, PyInstaller spec, aubio wheel build, signing config
docs/
```

Releases come from one tag with three artefacts: the Pi deploy (as today),
desktop installers (GitHub Releases plus the Tauri `latest.json`), and later
perhaps a `pip install` / Docker image of `core` for people with their own
Linux box.

### Phased plan

Each phase ships on its own and leaves the Pi working. Estimates are focused
working weeks for one person with agent help, and they are rough.

**Phase 0: spikes, no product changes (1 week)**
- Run today's server on a Mac with `QLC_HOST=localhost` against QLC+ 4.14.4
  and 5.3.1, with web access on. List what breaks; expected: `lightsctl.sh`
  exit, fixture paths, restart paths.
- Test `/loadProject` by hand with our workspace (the field name, the auth
  level, and whether 5.x opens our v4 workspaces unchanged).
- Freeze the server with PyInstaller on macOS arm64. Measure the size. Build
  an aubio wheel.
- Start Flask-SocketIO in `threading` mode on Windows with MOCK_DMX and see
  what fails.
- Output: a short spike note with the measured numbers. Update this doc.

**Phase 1: the host layer and portability, in `control-server/` (2 to 3
weeks, low show risk)**
- Add `host.py` with Pi/Mock implementations and move the existing `IS_LOCAL`
  / systemd / vcgencmd / nmcli / journald calls behind it. This is a pure
  refactor, tested with the existing pure-helper tests plus host fakes.
- Add capability flags to `/api/status` and have the UI hide Pi-only tiles.
- Set the data dir and fixture dirs from config (Pi defaults unchanged).
- Port AI scene generation from `lightsctl.sh`/`ai_scene.sh` to Python. The
  Pi gains too: one less bash/jq/xmllint path.
- Drop the `lightsctl.sh` hard exit in `init_runtime()`.
- Ship each as a normal patch release; nothing on the Pi changes behaviour.

**Phase 2: a threading run mode (2 to 3 weeks, highest technical risk)**
- An entry point that runs without gunicorn or eventlet (`async_mode=
  "threading"`), with the QLC+ bridge's `_call_on_hub` paths made safe in both
  modes. Add a `threading` scenario to `tests/_eventlet_stress.py` and run CI
  in both modes.
- The Pi stays on eventlet. Try threading on the Pi for one rehearsal later,
  not before a show.

**Phase 3: macOS desktop beta, attach mode (2 to 3 weeks)**
- `dist/desktop/`: a Tauri v2 shell (tray, window, updater, sidecar start and
  stop), a PyInstaller onedir with `server` and `mcp` entry points, signed
  and notarised in GitHub Actions.
- A `desktop_attach` host: find QLC+ on 9999, check its version (refuse
  4.14.1), push the workspace through `/loadProject`, plus a first-run screen.
- Loopback by default, with the "let phones connect" setting (password
  required), the port picked at start-up, and AI keys in the keychain.
- Test the mic (TCC) for audio react, the Local Network prompt, and WebGL
  and getUserMedia in WKWebView.

**Phase 4: Windows, managed QLC+, folder moves (3 to 5 weeks)**
- A Windows build (signing route decided; see the open questions), WebView2
  checks, and the MIDI port-sharing note.
- A `desktop_managed` host: fetch the pinned official QLC+ (after asking the
  maintainer), spawn it with `--open/--web`, supervise and restart it, and
  restore the look as the Pi watchdog does.
- With the seams in place, do the `core/ ui/ mcp/ dist/` move as one
  `git mv`-only PR, timed between show runs so open branches rebase once.
- Optional, any time: split `app.py` into Flask blueprints, one area per PR.

**Phase 5 (optional):** Linux desktop (AppImage; WebKitGTK checks), managed
mode on by default, and a "Lights as a local MCP server" button that writes
the Claude Desktop config for the user.

How this avoids stalling the show work:
- Phase 1 is refactors behind tests that already exist.
- Phase 2 sits behind a run-mode flag.
- Phases 3 and 4 live in `dist/desktop/` and new host modules.
- The only big file move is one mechanical PR at a time Griffen picks.

---

## Naming

"Lights Pi" says Raspberry Pi in the name, so a Mac user will reasonably ask
whether they need one. Three ways to handle it:

1. **Keep "Lights Pi" everywhere and add "Lights Pi Desktop."** It costs
   nothing, but it's confusing, and it ties the brand to one board.
2. **A new umbrella name with editions:** "<Name> for Raspberry Pi" and
   "<Name> Desktop", one site and one docs set. "Lights Pi" stays as the
   everyday name of the Pi edition and the repo name for a while. This is the
   recommended option.
3. **A studio brand umbrella:** "Riversway Lights", with "Lights Pi" and
   "Lights Desktop" under it. It reuses a name already in the LICENSE
   ("Riversway Studios"), but a studio name reads as one studio's internal
   tool.

Candidates for option 2, with what a quick check found on 2026-12-06:

| Name | Why | Quick check |
|---|---|---|
| **Cuehouse** | Cue-based, theatre-ish, short | No lighting product found in one web search; `cuehouse.com` is registered; GitHub `cuehouse` free; PyPI/npm free |
| **Houselight** | "House lights": theatre vocabulary, friendly | No DMX app found; `houselight.com` registered; GitHub user `houselight` exists; PyPI/npm free |
| **Rigwise** | About the rig; suits the AI/MCP angle | No product found; `rigwise.com` registered; GitHub user `Rigwise` exists; PyPI/npm free |
| ~~Footlight~~ | | **Taken**: an existing Mac DMX lighting console on the App Store. Ruled out |

`.app` domains couldn't be checked from `whois` here. Registered `.com`s may
be parked and for sale.

How to check a name properly before choosing:
1. **Trademarks.** USPTO search (tmsearch.uspto.gov) in classes 9
   (software) and 42 (SaaS), plus EUIPO/WIPO via TMview, and UK IPO if UK
   users matter.
2. **Stores.** Mac App Store, Microsoft Store, Google Play and the iOS App
   Store (people will look for a phone app).
3. **The web.** Search "<name> lighting", "<name> DMX" and "<name> show
   control", and look on the QLC+ forum.
4. **Handles and packages.** GitHub org or user, PyPI, npm, and the crates.io
   name if the Tauri crate is published.
5. **Domains.** `.com`, `.app` and `.io`.

Never put "QLC+" in the product name. Say "runs on QLC+" in the tagline.

---

## Open questions for Griffen

1. **Who is the desktop user?** A QLC+ user who wants a better front end
   (attach matters most) or a Lights Pi fan who doesn't want a Pi (managed
   matters most)? This sets the order of Phases 3 and 4.
2. **Mac first?** It's the lowest-risk platform (WKWebView is iPad Safari's
   engine). Is a Mac-only beta acceptable?
3. **Signing.** Are you OK with the Apple Developer fee? For Windows: Azure
   Artifact Signing (individuals in the US or Canada only), a CA certificate,
   or ship unsigned at first?
4. **Workspace ownership in attach mode.** Is "Lights owns the workspace and
   loads it into your QLC+" acceptable? It replaces whatever show they have
   open.
5. **QLC+ 4 or 5.** The Pi runs 4.14.4. New desktop users will download
   5.3.x. Do we support both, and test against both in CI?
6. **Talk to the QLC+ maintainer** before managed mode downloads their
   builds, and before any bundling? It's courteous and could lead to a
   listing on their site.
7. **eventlet.** Is the threading run mode worth doing for its own sake? It
   would let the Pi leave a deprecated library too, after a rehearsal.
8. **Licence and price.** The repo is MIT. Is the desktop edition free and
   open too, or a paid build of open code?
9. **Linux desktop:** in scope, or later?
10. **Name:** which direction (keep, editions, or studio brand), and any names
    you already like?

---

## Sources

Packaging and runtimes
- Electron updates: https://www.electronjs.org/docs/latest/tutorial/updates
- Electron code signing (incl. the Windows EV/hardware-key note): https://www.electronjs.org/docs/latest/tutorial/code-signing
- electron-updater targets (third-party mirror of electron-builder docs): https://mintlify.com/electron-userland/electron-builder/guides/auto-update/setup
- Size comparisons (third-party): https://dev.to/gethopp/tauri-vs-electron-performance-bundle-size-and-the-real-trade-offs-1el4, https://betterstack.com/community/guides/scaling-nodejs/tauri-vs-electron-vs-deno-vs-electrobun/, https://dev.to/akashpattnaik/leaving-electronjs-to-the-past-3mkl
- Tauri sidecar: https://v2.tauri.app/develop/sidecar/
- Tauri updater: https://v2.tauri.app/plugin/updater/
- Tauri distribution: https://v2.tauri.app/distribute/
- Tauri size: https://tauri.app/concept/size/
- WKWebView mic in Tauri: https://github.com/tauri-apps/tauri/issues/2338, https://github.com/tauri-apps/wry/issues/1195
- WKWebView getUserMedia without a UI delegate: https://developer.apple.com/forums/thread/734363
- WebKitGTK permissions (Wails docs): https://v3.wails.io/features/windows/permissions
- pywebview: https://pypi.org/pypi/pywebview/json, https://pywebview.flowrl.com/guide/installation.html, https://pywebview.flowrl.com/guide/web_engine.html, https://pywebview.flowrl.com/guide/freezing.html
- PyInstaller usage (codesign, entitlements, onefile caveats): https://pyinstaller.org/en/stable/usage.html
- PyInstaller false positives: https://groups.google.com/g/pyinstaller/c/wLCneDALnyY, https://discuss.python.org/t/pyinstaller-false-positive/43171
- Briefcase macOS / Windows / platforms: https://briefcase.beeware.org/en/stable/reference/platforms/macOS/index.html, https://briefcase.beeware.org/en/stable/reference/platforms/windows/index.html, https://briefcase.beeware.org/en/stable/reference/platforms/index.html
- gunicorn on Windows: https://flask.palletsprojects.com/deploying/gunicorn/, https://waitress.readthedocs.io/en/stable/, https://github.com/benoitc/gunicorn/issues/524
- eventlet migration guidance: https://eventlet.readthedocs.io/en/latest/asyncio/migration.html; OpenStack removal goal: https://governance.openstack.org/tc/goals/selected/remove-eventlet.html
- Flask-SocketIO deployment: https://flask-socketio.readthedocs.io/en/latest/deployment.html
- Wheels: https://pypi.org/pypi/aubio/json, https://pypi.org/pypi/python-rtmidi/json, https://pypi.org/pypi/sounddevice/json, https://python-sounddevice.readthedocs.io/en/latest/installation.html
- macOS mic entitlement: https://developer.apple.com/documentation/bundleresources/entitlements/com.apple.security.device.audio-input
- TCC responsible process: https://www.qt.io/blog/the-curious-case-of-the-responsible-process, https://developer.apple.com/forums/thread/805245
- macOS Local Network privacy: https://developer.apple.com/forums/thread/814226, https://developer.apple.com/forums/thread/757824, https://eclecticlight.co/2026/01/14/how-local-network-privacy-could-affect-you/
- Apple notarisation: https://developer.apple.com/documentation/security/notarizing-macos-software-before-distribution
- Azure Artifact Signing: https://learn.microsoft.com/en-us/azure/artifact-signing/quickstart, https://learn.microsoft.com/en-us/azure/artifact-signing/faq, https://azure.microsoft.com/en-us/pricing/details/artifact-signing/
- pystray: https://pystray.readthedocs.io/en/latest/usage.html

QLC+
- Repository, licence (`COPYING`), build recipes, webaccess sources: https://github.com/mcallegari/qlcplus
- Licence text: https://github.com/mcallegari/qlcplus/blob/master/COPYING
- Downloads: https://www.qlcplus.org/download
- Command-line parameters: https://github.com/mcallegari/qlcplus-docs/tree/master/pages/12.advanced/03.command-line-parameters
- Web API (v5): https://github.com/mcallegari/qlcplus-docs/blob/master/pages/12.advanced/01.web-interface/default.v5.md
- Headless recipe on the forum: https://forum.qlcplus.org/viewtopic.php?p=61405
- Connection-wedge fix: commit `371deebde4a71eadcffd42af17a3f29f2c038ecd` in the repo above
- DMX USB plugin docs: https://github.com/mcallegari/qlcplus-docs/blob/master/pages/10.plugins/02.dmx-usb/default.v4.md
- Disabling Apple's FTDI driver: https://github.com/mcallegari/qlcplus-docs/blob/master/pages/10.plugins/disable-apple-serial-vcp-driver/default.v4.md, https://support.enttec.com/dmx/usbdmx-dmx-usb-pro-70304/macos-software-not-recognizing-dmx-usb-pro
- Projects built on the QLC+ Web API: https://github.com/h3ndrk/qlcplus-mqtt, https://github.com/Hantick/LB-QLC-Control, https://community.openhab.org/t/some-basic-dmx-questions/89895, https://github.com/Aircoookie/WLED/wiki/Compatible-software, https://forum.qlcplus.org/viewtopic.php?p=73484

Naming
- Footlight (Mac App Store): https://apps.apple.com/us/app/footlight/id1074043380
- Checks of the other names were `whois`, the GitHub users API, PyPI and npm lookups, and web searches, all run on 2026-12-06.
