# Operations guide

Everything for running a lights-pi install from your workstation: the `lightsctl.sh` command reference, everyday workflows, configuration, hardware, fixtures, workspaces, branding, remote access, and the command-line scene and group tools. For problems, see [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

- [Command reference](#command-reference)
- [Workflow examples](#workflow-examples)
- [Configuration](#configuration)
- [Hardware setup](#hardware-setup)
- [Fixture and workspace management](#fixture--workspace-management)
- [Customization and branding](#customization--branding)
- [Tailscale (remote access)](#tailscale-remote-access)
- [Project structure](#project-structure)
- [AI scene generation from the command line](#ai-scene-generation-beta)
- [Fixture groups from the command line](#fixture-groupszones)

---

## Command Reference

### Core Commands

| Command | Description |
|---------|-------------|
| `validate` | Pre-flight validation of config and connectivity |
| `doctor` | Comprehensive health check with recommendations |
| `health` | Quick status check (service, web UI, USB, resources) |
| `test-dmx` | Verify ENTTEC USB and DMX output capability |
| `backup` | Pull QLC+ config to local storage |
| `restore <file>` | Restore QLC+ config from backup |

<details>
<summary><b>📦 Provisioning Commands</b></summary>

```bash
setup-full                    # Full provisioning: setup then harden (recommended)
setup                         # Base install (requires WIFI1_SSID/PSK, WIFI2_SSID/PSK)
harden                        # Firewall, watchdog, unattended upgrades, udev rule
qlc-web [status|close|open]   # QLC+'s own page (:9999) closed to the network (default) or open
add-key [pubkey]              # Install local SSH public key on the Pi
disable-password-auth         # Disable SSH password login (run add-key first)
static-ip <ip/prefix> <gw>   # Set a static IP on the active wlan0 profile
update                        # apt update && apt upgrade on the Pi
update-qlc                    # Install lights-pi's fixed QLC+ build and restart it
```

**What `setup` does:**
- Reads the Pi model from `/proc/device-tree/model` (`PI_MODEL=3|4|5` overrides it)
- Stops before changing anything if a Pi 5 runs a 32-bit OS
- Sets hostname and installs required packages
- Configures dual WiFi (studio network takes priority)
- Installs QLC+ with automatic retry on network hiccups
- Creates and enables `qlcplus-web.service` with headless Qt
- Adds Pi user to `dialout` group for ENTTEC USB access
- Configures persistent systemd journal logs
- **Pi 3 only:** Applies performance optimizations (see below)

**Pi 3 Performance Optimizations:**
On a Pi 3, the following optimizations are automatically applied:
- Reduces GPU memory to 16MB (more RAM for QLC+)
- Disables Bluetooth (saves CPU and memory)
- Disables HDMI output (saves power)
- Increases swap to 512MB (better for low memory)
- Limits journal size to 500MB (weeks of history)
- Sets CPU governor to performance mode (better for real-time lighting)
- Disables unnecessary services

> **Note:** A reboot is recommended after setup to apply all Pi 3 optimizations.

**Raspberry Pi 5** (and Pi 500, Compute Module 5):

- Flash **Raspberry Pi OS Lite (64-bit)**.
- The first `control-install` takes longer than on a Pi 3: a 64-bit OS has no
  prebuilt `numpy` or `python-rtmidi` for its Python, so they compile on the Pi
  (as on a 64-bit Pi 4).
- Use the official **27 W USB-C supply**. On a 3 A supply the Pi 5 runs, but
  limits its USB ports to 600 mA in total, which the DMX interface shares.
  The [pre-show check](PRESHOW.md) warns about it.
- The clock battery is optional. With the official **rechargeable** battery
  (ML-2020) fitted, turn on trickle charging, which is off by default:

  ```bash
  RTC_CHARGE=1 ./lightsctl.sh setup
  ```

  This writes `dtparam=rtc_bbat_vchg=3000000` under `[pi5]` in
  `/boot/firmware/config.txt`; reboot, then
  `cat /sys/class/rtc/rtc0/charging_voltage` shows `3000000`. **Never turn it
  on with a CR2032 or a lithium-ion cell in the socket.** To turn it off,
  delete that line and reboot.

**What `harden` does:**
- Installs `ufw` and opens SSH (22), mDNS, HTTP and HTTPS (80, 443), the
  control server (5000) and OSC (8000/udp). It keeps rules other installers
  added (the MCP server's 5001) instead of resetting them.
- Keeps [QLC+'s own web page](#qlcs-own-web-page-port-9999) (9999) closed, as
  `setup` does (`QLC_WEB_LAN=1` leaves it open)
- Configures unattended security upgrades
- Enables hardware watchdog (auto-reboots on kernel hang)
- Creates udev rule so ENTTEC always appears at `/dev/dmx0`

</details>

<details>
<summary><b>🔒 QLC+'s own web page (port 9999)</b></summary>

QLC+'s page has no login and drives DMX past the control server's password,
limits and logs. QLC+ listens on every interface and has no setting for that,
so `setup` (and `harden`) close port 9999 to the network with a firewall rule.
The control server on the same Pi is unaffected.

| You want | Do this |
|---|---|
| QLC+'s page from your computer | `./lightsctl.sh open-web`: forwards the port over SSH until you press Ctrl-C |
| It from a phone, anywhere on your tailnet | `./lightsctl.sh tailscale-https install`, then `https://<pi-name>.<tailnet>.ts.net:9443` (behind the Lights password) |
| It open to the whole network, no login | `QLC_WEB_LAN=1` in `.env`, then `./lightsctl.sh qlc-web open` |
| To close it on a Pi set up before this | `./lightsctl.sh qlc-web close` |
| To check | `./lightsctl.sh qlc-web status` |

`qlc-web` changes this one rule and restarts nothing, so it is safe with a show
running. With `QLC_WEB_LAN=1`, keep it in `.env`: a later `setup` or `harden`
without it closes the port again.

`https://lights.local/qlc/` (`ssl-nginx`) asks for the Lights password but only
partly works: the page loads, its live connection and its Simple Desk link
don't. Use one of the ways above.

**The rule.** An nftables table of its own, `inet lights_qlc_web`
(`/etc/lights-pi/qlc-web-guard.nft`), refuses TCP 9999 over IPv4 and IPv6 on
every interface but loopback, the tailnet included. It sets no default policy
and touches no other rules, so SSH, 5000, 5001, OSC, mDNS, Art-Net/sACN,
Tailscale and your own `ufw` rules are as they were. The
`lights-qlc-web-guard` service loads it at every boot. An `ufw allow 9999` does
not override it.

To remove it by hand on the Pi:

```bash
sudo systemctl disable --now lights-qlc-web-guard
```

</details>

<details>
<summary><b>🔍 Service Management Commands</b></summary>

```bash
status                        # systemd status for qlcplus-web.service
restart                       # Restart qlcplus-web.service
logs                          # Last 80 lines from the service journal
logs-errors                   # Show only ERROR and WARN lines from logs
tail                          # Follow service logs live
health                        # Service + web UI + USB + disk + memory + CPU temp
diagnose                      # Full diagnostic dump (health + logs + wifi + uptime)
check                         # Ping + SSH pre-flight connectivity check
validate                      # Pre-flight validation (config, connectivity, dependencies)
doctor                        # Comprehensive health check with recommendations
perf [seconds]                # Monitor CPU, memory, network usage over time (default: 10s)
benchmark                     # Test system performance (web UI latency, network speed)
```

</details>

<details>
<summary><b>💡 QLC+ Commands</b></summary>

```bash
qlc-version                   # Run qlcplus --version on the Pi
qlc-headless                  # Push Qt platform fix (sets QT_QPA_PLATFORM=minimal)
deploy-workspace <file.qxw> [name]   # Upload via the control server and switch to it
pull-workspace [output.qxw]   # Download current workspace from Pi
list-fixtures                 # Show installed fixture definitions
install-fixture <file.qxf>    # Upload and install custom fixture definition
test-dmx                      # Verify ENTTEC USB and DMX output capability
open-web                      # Open QLC+'s own page (over SSH when port 9999 is closed)
```

</details>

<details>
<summary><b>🌐 Network / WiFi Commands</b></summary>

```bash
wifi                          # Dump configured networks (NetworkManager profiles)
wifi-list                     # List all configured and available WiFi networks
wifi-add-network <ssid> <pass> [priority]  # Add a new WiFi network (persists across reboots)
wifi-connect <ssid>           # Connect to a specific WiFi network
wifi-test                     # End-to-end connectivity test (IP, gateway, DNS, internet)
wifi-reconf                   # Reload network configuration (nmcli connection reload)
wifi-status                   # Show current SSID and wlan0 address
wifi-diagnose                 # Comprehensive WiFi diagnostics
wifi-reconnect                # Force disconnect and reconnect to best network
wifi-edit                     # Edit the Wi-Fi config in $EDITOR
wifi-watchdog-install         # Install auto-recovery watchdog (checks every 2 min)
wifi-watchdog-status          # Show watchdog timer status
wifi-watchdog-logs            # Show watchdog log history
wifi-watchdog-uninstall       # Remove the watchdog
scan [--deep]                 # Scan network for Raspberry Pi devices
```

**WiFi Watchdog:**
The WiFi watchdog is a systemd timer that runs every 2 minutes on the Pi. It checks if `wlan0` has an IP and can reach the default gateway. If connectivity is lost, it automatically reconnects. After 3 consecutive failures, it restarts NetworkManager entirely. Install it once and forget about it:
```bash
./lightsctl.sh wifi-watchdog-install
```

**WiFi Connectivity Test:**
Quick end-to-end test that verifies interface status, IP assignment, SSID connection, signal strength, gateway reachability, DNS resolution, and internet access:
```bash
./lightsctl.sh wifi-test
```

</details>

<details>
<summary><b>🖥️ System Commands</b></summary>

```bash
backup                        # Pull QLC+ config dirs to BACKUP_STORAGE
restore <backup.tar.gz>       # Restore QLC+ config from backup and restart service
lsusb                         # Show USB devices (ENTTEC should appear)
os-version                    # Show Raspberry Pi OS and kernel version
hdmi-disable                  # Disable HDMI output to save power
reboot                        # Reboot the Pi
poweroff                      # Shut down the Pi
ssh                           # Open an interactive shell on the Pi
edit <path>                   # Edit an arbitrary file on the Pi
```

</details>

<details>
<summary><b>🔒 TLS/SSL Commands</b></summary>

```bash
setup-ssl                     # Complete SSL setup: mkcert cert + nginx config (recommended!)
gen-cert [days]               # Generate self-signed cert/key in certs/ (default: 730 days)
gen-cert-mkcert               # Generate locally-trusted cert using mkcert (no browser warnings)
ssl-nginx [cert] [key]        # Configure nginx with SSL + reverse proxy to QLC+
ssl-proxy [cert] [key]        # Install stunnel, redirect 443 → QLC_PORT (simpler alternative)
```

**SSL Setup Options:**

1. **Recommended: One-command setup with mkcert**
   ```bash
   ./lightsctl.sh setup-ssl
   ```
   - Installs mkcert (via Homebrew) if needed
   - Generates locally-trusted certificate
   - Configures nginx with SSL + reverse proxy
   - No browser warnings!
   - Access: `https://lights.local/` and `https://lights.local/qlc/`

2. **Manual: Self-signed certificate**
   ```bash
   ./lightsctl.sh gen-cert 365
   ./lightsctl.sh ssl-nginx
   ```
   - Creates self-signed certificate
   - Browser will show security warning (expected)
   - Still encrypted, just not trusted by default

3. **Alternative: stunnel (simpler)**
   ```bash
   ./lightsctl.sh gen-cert
   ./lightsctl.sh ssl-proxy
   ```
   - Uses stunnel instead of nginx
   - Less flexible but easier setup
   - Also redirects 443 to QLC+'s page, which speaks no TLS; with port 9999
     closed (the default) that leaves 443 unreachable from the network. Use
     `ssl-nginx`

</details>

<details>
<summary><b>🌐 Landing Page Commands</b></summary>

```bash
landing-setup                 # Install nginx and deploy the landing page (first time)
landing-deploy                # Push updated landing/index.html (no nginx reinstall)
```

Serves a simple branded page at `http://lights.local` (or `https://lights.local` if SSL configured) with a link to the control server and, where [it can be reached](#landing-page-qlc-button), QLC+'s own page.

**Customization:**
Set these variables in `.env` to customize the landing page:
- `LANDING_TITLE` - Browser title
- `LANDING_STUDIO_NAME` - Studio name displayed
- `LANDING_SUBTITLE` - Subtitle text
- `LANDING_BUTTON_TEXT` - Button text
- `LANDING_FOOTER_TEXT` - Footer text

</details>

### Makefile Shortcuts

All commands have `make` shortcuts for convenience:

<details>
<summary><b>View Makefile Examples</b></summary>

```bash
# Provisioning
make setup-full
make setup
make harden
make add-key
make static-ip IP=192.168.1.50/24 GW=192.168.1.1

# Service Management
make status
make restart
make logs
make logs-errors
make health
make diagnose
make validate
make doctor
make perf DURATION=30
make benchmark

# QLC+
make deploy WS=workspaces/studio.qxw
make set-default WS=workspaces/studio.qxw
make pull OUTPUT=custom.qxw
make list-fixtures
make install-fixture FIXTURE=path/to/fixture.qxf
make test-dmx
make open

# Network
make wifi-status
make scan

# System
make backup
make restore BACKUP=backups/qlcplus-backup-20260305T203838Z.tar.gz
make os-version
make reboot

# Landing Page
make landing-setup
make landing-deploy
```

</details>

---

## Workflow Examples

### Initial Setup
```bash
# 1. Validate your local environment
./lightsctl.sh validate

# 2. Run full provisioning
WIFI1_SSID="SetupNet" WIFI1_PSK="setup-pass" \
WIFI2_SSID="StudioNet" WIFI2_PSK="studio-pass" \
./lightsctl.sh setup-full

# 3. Set up HTTPS (recommended)
./lightsctl.sh setup-ssl

# 4. Deploy landing page
./lightsctl.sh landing-setup

# 5. Verify everything is working
./lightsctl.sh doctor
./lightsctl.sh test-dmx
```

### Daily Operations
```bash
# Check system health
./lightsctl.sh health

# View recent errors
./lightsctl.sh logs-errors

# Deploy a workspace
./lightsctl.sh deploy-workspace workspaces/studio.qxw

# Pull workspace after making changes in web UI
./lightsctl.sh pull-workspace workspaces/studio-updated.qxw

# Create backup
./lightsctl.sh backup
```

### Troubleshooting
```bash
# Run comprehensive diagnostics
./lightsctl.sh doctor

# Monitor performance in real-time
./lightsctl.sh perf 30

# Test network and system performance
./lightsctl.sh benchmark

# Find Pi on network if hostname not resolving
./lightsctl.sh scan

# Check DMX hardware and configuration
./lightsctl.sh test-dmx
```

### Updating the Control Server — Common Pitfalls

> **⚠️ `./lightsctl.sh update` does NOT deploy lights-pi code.**
> It only runs `sudo apt update && apt upgrade` on the Pi. To push your
> latest `control-server/` changes from the workstation, use:
>
> ```bash
> bash scripts/deploy.sh
> ```
>
> That rsyncs `control-server/`, `scripts/`, and `lightsctl.sh` to the Pi
> and restarts `lighting-control.service`. Without it, the Pi keeps running
> whatever code was last deployed.

After a deploy, check the Pi in one command:

```bash
./lightsctl.sh deploy-check
```

It reads the services, `/healthz`, the deployed commit (against this
checkout's `HEAD`, or `--commit <sha>`), the pre-show check and the warnings
logged since the restart, prints one line per check, and exits 1 if any
failed. The pre-show check writes a test level to one unused DMX channel and
puts it back, as "Run check" on the page does; `--no-preshow` leaves it out.
`--guards` also presses GO and Back on the active cue stack naming a cue that
doesn't exist: the server must refuse both and stay where it is. Only use it
on a server newer than v2.48.0: an older one has no such guard and would move a cue.

A few related gotchas worth knowing:

- **MCP server installs separately.** `./lightsctl.sh mcp-install` is not
  part of initial provisioning. Until you run it, Pi-health will report
  `lighting-mcp: not_installed` (post-v2.13.1). See [docs/MCP_SERVER.md](MCP_SERVER.md).
- **Hard-refresh the browser after deploy.** ⌘⇧R (macOS) or Ctrl⇧R (Win/Linux)
  to bust the cached CSS/JS — otherwise you'll keep seeing the old UI even
  after the service restarts.
- **Don't edit `.env` on the workstation expecting it to deploy.** `deploy.sh`
  excludes `.env` so production secrets on the Pi aren't clobbered. Edit it
  on the Pi directly (`./lightsctl.sh ssh`, then `nano ~/control-server/.env`).

---

## Configuration

### Environment Variables

Create `.env` from `.env.example`:

```bash
cp .env.example .env
```

<details>
<summary><b>View Configuration Options</b></summary>

| Variable                | Default                  | Description                          |
| ----------------------- | ------------------------ | ------------------------------------ |
| `PI_HOST`               | `lights.local`           | Pi hostname or IP                    |
| `PI_USER`               | `pi`                     | SSH username (customize per rig)     |
| `PI_HOSTNAME`           | `lights`                 | mDNS hostname set on the Pi          |
| `QLC_PORT`              | `9999`                   | QLC+ web UI port                     |
| `QLC_WEB_LAN`           | `0`                      | `1` leaves QLC+'s page (no login) open to the network (`setup`, `harden`, landing page) |
| `QLC_TUNNEL_PORT`       | _(`QLC_PORT`)_           | Port on your computer for `open-web`'s SSH forwarding |
| `SSH_KEY`               | _(none)_                 | Path to SSH private key              |
| `BACKUP_STORAGE`        | `./backups`              | Local backup destination             |
| `SSL_CERT`              | `certs/qlc.crt`          | TLS certificate for ssl-proxy        |
| `SSL_KEY`               | `certs/qlc.key`          | TLS private key for ssl-proxy        |
| `LANDING_TITLE`         | `Lighting Controller`    | Landing page browser title           |
| `LANDING_STUDIO_NAME`   | `Your Studio`            | Studio name displayed on landing page|
| `LANDING_SUBTITLE`      | `Lighting Controller`    | Subtitle text on landing page        |
| `LANDING_BUTTON_TEXT`   | `Lighting Control`       | Button text on landing page          |
| `LANDING_FOOTER_TEXT`   | `lights.local`           | Footer text on landing page          |
| `AI_PROVIDER`           | `openai`                 | AI backend: `openai`, `anthropic`, or `ollama` |
| `AI_API_KEY`            | _(none)_                 | API key (not needed for ollama)      |
| `AI_MODEL`              | `gpt-4.1` (OpenAI)       | Model name for the chosen provider (`claude-sonnet-4-6` when `AI_PROVIDER=anthropic`) |
| `ANTHROPIC_MODEL`       | `claude-sonnet-4-6`      | Anthropic model override (used as a failover target or to pin a model) |
| `OPENAI_MODEL`          | `gpt-4.1`                | OpenAI model override (same use)     |
| `AI_PROVIDER_FAILOVER`  | _(none)_                 | Comma-separated provider order to try on failure, e.g. `anthropic,openai`. Applies to Chat, Ask AI, commands, summaries and scene generation. An [extension](EXTENSIONS.md#ai-providers) can add providers ahead of these |
| `AI_SCENE_STYLE`        | `complete`               | Default scene style                  |
| `AI_SCENE_VARIATIONS`   | `1`                      | Default number of variations         |
| `LIGHTS_PASSWORD`       | _(none)_                 | Shared login password. Unset = open mode (no auth). Set it with `./lightsctl.sh set-password` |
| `FLASK_SECRET_KEY`      | _(random per restart)_   | Session-signing key — set this alongside `LIGHTS_PASSWORD` so restarts don't log everyone out |
| `LIGHTS_ALLOWED_HOSTS`  | _(none)_                 | Extra host names the server answers to, comma-separated; `*` turns the check off (Pi `.env`) |
| `TAILSCALE_HOST`        | _(none)_                 | The Pi's Tailscale name, added to the allowed origins and host names (Pi `.env`) |
| `BRAND_NAME`            | `Lights Pi`              | Install name in the header, tab title and installed app (Pi `.env`) |
| `BRAND_SHORT_NAME`      | _(derived)_              | Home-screen label, 12 characters max (Pi `.env`) |
| `BRAND_ACCENT`          | `#ff6a1f`                | Action colour as a hex value (Pi `.env`) |
| `BOOT_RESTORE`          | `1`                      | Put the last look back after a cold boot; `0` disables (Pi `.env`) |
| `QLC_WATCHDOG`          | `1`                      | Watch the QLC+ link and report it in the Check tab; `0` disables (Pi `.env`) |
| `QLC_AUTO_RESTART`      | `1`                      | Let the watchdog restart a wedged QLC+; `0` reports only (Pi `.env`) |
| `RF_HISTORY_INTERVAL_S` | `900`                    | Seconds between RF scans kept as history; `0` disables (Pi `.env`) |
| `QLC_HOST`              | `localhost`              | Host of the QLC+ web socket; the port is `QLC_PORT` (Pi `.env`) |
| `LIGHTS_DATA_DIR`       | `~/.qlcplus`             | Where the control server keeps its data, [below](#data-directory) (Pi `.env`) |
| `QLC_WORKSPACE`         | _(`default.qxw` in the data directory)_ | Path to the `.qxw` workspace to use (Pi `.env`) |
| `QLC_FIXTURE_DIR`       | _(none)_                 | Extra directory searched for `.qxf` fixture definitions (Pi `.env`); takes priority over user/system definitions and is rescanned when definitions reload |
| `QLC_USER_FIXTURE_DIR`  | _(QLC+'s user folder)_   | Where your own definitions are read and saved (Pi `.env`) |
| `QLC_SYSTEM_FIXTURE_DIR` | _(QLC+'s library)_      | Where QLC+'s shipped definitions are (Pi `.env`) |
| `MOCK_DMX_PERSIST`      | `0`                      | With `MOCK_DMX=1`, keep the scratch workspace between runs (Pi `.env`) |
| `CONTROL_TLS_PORT`      | `5443`                   | HTTPS port added to the allowed origins for `tailscale-https` (Pi `.env`) |

The control server reads its own settings (`AI_*`, `LIGHTS_PASSWORD`,
`BRAND_*`, `MOCK_DMX`, `OSC_*`, `CHAT_DB_PATH`, ...) from
`~/control-server/.env` on the Pi. See [docs/CUSTOMIZATION.md](CUSTOMIZATION.md)
for branding.

#### Data directory

`LIGHTS_DATA_DIR` moves everything the control server saves: the workspace and
its sidecar files (groups, timelines, stacks, effects, palettes, snapshots,
show state), settings, the chat database, cue audio and `extensions/`. It is
created if it doesn't exist. Nothing is moved for you. Fixture definitions stay
in QLC+'s own user folder, because that is the only place QLC+ reads them.

`QLC_WORKSPACE`, `CHAT_DB_PATH` and `LIGHTS_EXTENSIONS_DATA_DIR` still win over
it; the sidecar files sit next to the workspace, wherever that is.

Leave it unset on a Pi. QLC+ keeps reading its own fixture definitions from
`~/.qlcplus/fixtures`, and `lightsctl.sh backup`, the backup timer and
`set-default-workspace` all work on `~/.qlcplus`.

> **Note:** Use `PI_HOSTNAME`, not `HOSTNAME` — the latter is a macOS shell builtin that will silently override your value.

</details>

### Authentication

By default the control server is **open** — anyone on the network (or
Tailscale tailnet, or Funnel) can drive the rig. To require a login, run
this from your workstation:

```bash
./lightsctl.sh set-password
```

It asks for the password twice, writes `LIGHTS_PASSWORD` into
`~/control-server/.env` and `~/mcp-server/.env` on the Pi (adding a
`FLASK_SECRET_KEY` so restarts don't sign everyone out), restarts both
services and checks the control server now asks for a login. The password
goes over ssh on stdin, never on a command line. `--clear` turns the login
off again. Passwords need 8 or more plain ASCII characters and no `'`.

To set it by hand instead, put the same line in both files and restart
`lighting-control` and `lighting-mcp`:

```bash
LIGHTS_PASSWORD='some-shared-secret'
FLASK_SECRET_KEY=$(openssl rand -hex 32)   # keeps sessions alive across restarts
```

- The web UI shows a login screen; the session is a signed, HttpOnly cookie
  ("Remember me" extends it to 30 days).
- Five failed login attempts from an IP lock it out for 60 seconds. Over
  Tailscale HTTPS each device is counted separately, so one locked-out
  browser doesn't lock out the others or the MCP server.
- `/healthz` stays reachable without a login so the systemd watchdog keeps
  working.
- Scripts and other programs can skip the login by sending
  `Authorization: Bearer <LIGHTS_PASSWORD>` with each request. Wrong
  tokens count toward the same per-IP lockout (429 with `Retry-After`).
- The MCP server (`mcp-server/`) enforces the same `LIGHTS_PASSWORD` as a
  Bearer token on `/mcp`, and sends it to the control server on every tool
  call, so set it in `~/mcp-server/.env` too — see
  [MCP_SERVER.md](MCP_SERVER.md#auth).

- Changing `LIGHTS_PASSWORD` signs everyone out: a session is only good for
  the password it was made with.
- `GET /api/auth/check` answers 204 when the caller may use the server and
  401 when not. nginx uses it to put `https://lights.local/qlc/` behind the
  same login.

**In every mode, password or not:**

- The server answers only to local-network host names: IP addresses,
  `localhost`, names without a dot, and names ending in `.local`, `.lan`,
  `.home`, `.home.arpa`, `.internal`, `.localdomain` or `.ts.net`, plus
  `PI_HOST`, `PI_HOSTNAME` and `TAILSCALE_HOST`. Anything else gets 421:
  that stops a web page pointing its own domain at the Pi (DNS rebinding).
  If you reach the Pi by a public domain of your own, add it to
  `LIGHTS_ALLOWED_HOSTS`. The MCP server on port 5001 applies the same
  rule, reading the same settings from `~/mcp-server/.env`.
- Writes (POST, PUT, PATCH, DELETE) from a web page on another site are
  refused with 403, so a page someone opens on the venue Wi-Fi can't black
  out the rig. Programs that send no `Origin` header (the MCP server, curl,
  scripts) are unaffected. A page served from another port of the Pi counts
  as another site; add its origin to the allowed origins if it needs to write.

This is a single shared password, not multi-user accounts — fine for a
studio rig, not meant to survive being exposed to the open internet. If
you expose the control server via Tailscale Funnel, set `LIGHTS_PASSWORD`
first; Funnel puts the rig on the public internet.

### Static IP Configuration

```bash
./lightsctl.sh static-ip 192.168.1.50/24 192.168.1.1
# or: make static-ip IP=192.168.1.50/24 GW=192.168.1.1
```

### HTTPS Setup

**Recommended: One-command setup with mkcert**
```bash
./lightsctl.sh setup-ssl
```

This will:
1. Install mkcert (via Homebrew) if not already installed
2. Install the mkcert local CA (makes your system trust the certs)
3. Generate a locally-trusted certificate for `lights.local`
4. Upload the certificate to your Pi
5. Configure nginx with SSL and reverse proxy to QLC+

After setup, access your lighting controller securely:
- `https://lights.local/` → Landing page
- `https://lights.local/qlc/` → QLC+ web interface

No browser warnings - the certificate is fully trusted!

**Alternative: Self-signed certificate**
```bash
./lightsctl.sh gen-cert        # Generate self-signed certificate
./lightsctl.sh ssl-nginx       # Configure nginx with SSL
```

**Simple option: stunnel**
```bash
./lightsctl.sh gen-cert        # Generate certificate
./lightsctl.sh ssl-proxy       # Install stunnel
```

### Landing Page QLC+ Button

The button follows the address you opened the page on: on the tailnet it goes to
`:9443` (`tailscale-https`). On the local network it appears only with
`QLC_WEB_LAN=1`, since [port 9999](#qlcs-own-web-page-port-9999) is closed
otherwise. After changing that in `.env`, redeploy:

```bash
./lightsctl.sh landing-deploy
```

---

## Hardware Setup

### Connecting ENTTEC DMX USB Pro

Plug into the Pi, then verify detection:

```bash
./lightsctl.sh test-dmx    # Comprehensive DMX hardware check
./lightsctl.sh lsusb       # Expect: FTDI DMX USB PRO
./lightsctl.sh health      # Confirms service + web UI + USB all green
```

After `harden` is run, the device gets a stable symlink at `/dev/dmx0` via udev, so QLC+ always finds it regardless of which USB port it's in.

---

## Fixture & Workspace Management

### Managing Fixtures

```bash
# List installed fixture definitions
./lightsctl.sh list-fixtures

# Install a custom fixture definition
./lightsctl.sh install-fixture path/to/custom-fixture.qxf
```

### Managing Workspaces

Open the QLC+ designer with `./lightsctl.sh open-web` to configure fixtures, DMX addresses, and workspace layout.

```bash
# Upload a workspace and make it the active one (same as switching in the UI)
./lightsctl.sh deploy-workspace workspaces/studio.qxw

# Keep it under another name on the Pi
./lightsctl.sh deploy-workspace workspaces/studio.qxw friday

# Pull current workspace from Pi (after making changes in web UI)
./lightsctl.sh pull-workspace workspaces/studio-updated.qxw
```

Every fixture in a workspace needs its definition (`.qxf`) on the Pi. If one
is missing, QLC+ 4.14.4 opens a load-error dialog even when headless, and
its web server never starts: QLC+ runs, but nothing can connect, and the
watchdog's restarts hit the same dialog. The control server checks for this
before it switches workspaces or restores a snapshot, and refuses (409) with
the missing definitions named. `deploy-workspace` goes through the same
server (`POST /api/workspaces/import`, then `/api/workspaces/<name>/load`), so
it gets the same refusal and prints the server's message; the file stays on
the Pi as a named workspace and the active one is unchanged. It never edits
the QLC+ systemd unit. A name already on the Pi is refused (delete it in the UI
or pass another name). If the control server has a password, set
`LIGHTS_PASSWORD` in `.env` or the environment. QLC+ `4.14.4-0+lightspi2` and later log the errors
instead of opening the dialog. To recover, switch to another workspace in
the UI, or install the definition and `./lightsctl.sh restart`.

### Backups

```bash
# Create backup
./lightsctl.sh backup

# Restore from backup (asks first; --yes skips the question)
./lightsctl.sh restore backups/qlcplus-backup-20260305T203838Z.tar.gz

# List available backups
ls -lh backups/
```

Backups include `.config/qlcplus` and `.qlcplus` directories from the Pi.

A restore checks the file before it touches the Pi: it must be a readable
`.tar.gz` holding at least one of those two folders, and only those folders
are restored (a timer archive's copy of the code is left out). The file is
uploaded while everything still runs. Then QLC+ and the control server stop,
the current folders are moved to `<folder>.pre-restore-<time>` beside them,
and the backup is extracted. If the extract fails the folders are moved back.
The services are started again however it ends. The moved-aside copy stays
through the next two restores that succeed (the newest three are kept;
`RESTORE_KEEP_COPIES` changes that); delete it by hand when you are sure.
A show snapshot (`.zip`) is restored from the web UI, not with this command.

---

## Customization & Branding

Each install can carry its own name, accent colour, logo and extra CSS
without editing tracked files. See [docs/CUSTOMIZATION.md](CUSTOMIZATION.md)
for the full guide.

### Name, colour and logo

Set these in `~/control-server/.env` on the Pi, then restart the control
server (`./lightsctl.sh control-restart`):

```bash
BRAND_NAME="Your Studio"
BRAND_SHORT_NAME="Studio"
BRAND_ACCENT="#ff6a1f"
```

Logos and `theme.css` go straight onto the Pi; `deploy.sh` never overwrites or
removes them:

```bash
scp your-logo.webp <pi-user>@<pi-host>:~/control-server/static/logo.webp
```

Supported logo formats: `.webp`, `.png`, `.svg`, `.jpg` (checked in that
order). Without a logo the UI shows the default swatch mark.

### Landing Page Text

Customize text via `.env`:

```bash
LANDING_STUDIO_NAME="Your Studio"
LANDING_SUBTITLE="Lighting Controller"
LANDING_FOOTER_TEXT="lights.local"
```

Then redeploy: `./lightsctl.sh landing-deploy`

### QLC+ Workspace Compatibility

The Pi runs QLC+ **4.14** (4.x). Workspaces saved from QLC+ 5.x will not load
(the web UI appears blank). Convert by changing the version tag, removing
`BeatGenerator` and `Palette` elements. See [docs/CUSTOMIZATION.md](CUSTOMIZATION.md#qlc-workspace)
for details.

---

## Tailscale (Remote Access)

[Tailscale](https://tailscale.com) gives you secure remote access to the Pi
from anywhere — no port forwarding or dynamic DNS required.
See [docs/TAILSCALE.md](TAILSCALE.md) for the full setup guide.

### Quick Setup

```bash
# SSH into the Pi
./lightsctl.sh ssh

# Install and authenticate
curl -fsSL https://tailscale.com/install.sh | sh
sudo systemctl enable --now tailscaled
sudo tailscale up
# → Opens a URL to authorize the device on your tailnet
```

After authorization, the Pi is reachable from any device on your tailnet:

| Service | Tailscale URL |
|---------|---------------|
| Landing page | `http://lights.<tailnet>.ts.net` |
| QLC+ Web UI | `https://lights.<tailnet>.ts.net:9443` after `tailscale-https` |
| Control Server | `http://lights.<tailnet>.ts.net:5000` |
| MCP Server | `http://lights.<tailnet>.ts.net:5001` |

Tailscale bypasses `ufw` rules via the `tailscale0` interface — your local
firewall config remains unchanged.

---

## Project Structure

```
lights-pi/
├── lightsctl.sh              # Main CLI interface (all Pi management commands)
├── Makefile                  # Convenience shortcuts
├── .env                      # Local configuration (gitignored)
├── control-server/           # Flask control server (deployed to Pi at port 5000)
│   ├── app.py                # Routes, persistent QLC+ WebSocket, AI dispatch
│   ├── chat_store.py         # SQLite chat history
│   ├── event_bus.py          # SSE event stream
│   ├── audio_engine.py       # Audio-reactive / BPM engine
│   ├── midi_engine.py        # MIDI input
│   ├── osc_backend.py        # OSC input and feedback
│   ├── fixture_definitions.py # .qxf parser → authoritative channel roles
│   ├── gunicorn.conf.py      # gunicorn + eventlet worker config
│   ├── static/               # Per-install overrides (logo.*, theme.css; kept across deploys)
│   ├── templates/index.html  # Single-file control UI (HTML + CSS + JS)
│   ├── tests/                # pytest suite
│   └── requirements.txt      # Python dependencies
├── mcp-server/               # FastMCP server (port 5001), calls the control server
├── scripts/
│   ├── lib/                  # Utility libraries (sourced by lightsctl.sh)
│   │   ├── ai_scene.sh       # AI scene generation from the CLI (control-server/scene_gen.py)
│   │   ├── ai_scene_mock.sh  # Offline mock (control-server/scene_templates.py)
│   │   ├── backup.sh         # Backup/restore and system updates
│   │   ├── extract_fixtures.py # Enriched fixture JSON for AI prompts (.qxf-aware)
│   │   ├── fixture_groups.sh  # Group CRUD + group-scoped scene generation
│   │   ├── network.sh        # Network scanning and Pi discovery
│   │   ├── qlc.sh            # QLC+ operations (workspace, fixtures, DMX)
│   │   ├── scene_templates.sh # Templates from the CLI (control-server/scene_templates.py)
│   │   ├── system.sh         # System monitoring and diagnostics
│   │   ├── tls.sh            # Certificate generation and SSL proxy
│   │   ├── wifi.sh           # WiFi configuration management
│   │   └── workspace.sh      # Inject/extract scenes from .qxw workspaces
│   ├── provisioning/         # One-time setup scripts (run on Pi)
│   │   ├── setup.sh          # Base installation
│   │   └── harden.sh         # Security hardening
│   ├── services/             # systemd service installers (control, MCP, landing,
│   │                         #   Wi-Fi watchdog, Tailscale HTTPS, backups, ...)
│   └── debug/                # One-off diagnostic scripts
├── landing/                  # Landing page HTML (deployed to nginx)
├── scenes/examples/          # Reference AI-generated scene XML
├── workspaces/               # Versioned .qxw workspaces
├── studio.qxw                # Default studio workspace
├── docs/                     # Architecture and feature documentation
├── backups/                  # QLC+ configuration backups (gitignored)
└── certs/                    # TLS certificates (gitignored)
```

---

## AI Scene Generation (Beta)

Generate QLC+ scenes from natural language descriptions using AI. The system understands your fixture inventory and creates appropriate DMX values to match your desired mood or effect.

```bash
# Generate a scene
./lightsctl.sh generate-scene "warm sunset ambiance" --preview

# Generate with specific style
./lightsctl.sh generate-scene "party mode" --style modular --add-to-workspace

# Generate multiple variations and choose the best one
./lightsctl.sh generate-scene "dramatic spotlight" --variations 3 --preview

# Save to file
./lightsctl.sh generate-scene "dramatic spotlight" --output scenes/dramatic.xml
```

**Supported Styles:**
- **Complete:** Self-contained, ready-to-use scenes
- **Modular:** Composable layers (color, intensity, position)
- **Timeline:** Time-based sequences with keyframes
- **Reactive:** Audio/sensor-responsive scenes

**Scene Variations:**
Generate multiple variations of a scene and interactively select the best one:
```bash
# Generate 3 variations with interactive selection
./lightsctl.sh generate-scene "warm sunset" --variations 3

# Works with all options
./lightsctl.sh generate-scene "party lights" --variations 5 --style modular --add-to-workspace
```

**Scene Templates:**
Fast, predictable scenes from pre-defined templates (no AI required):
```bash
# List available templates
./lightsctl.sh list-templates

# Generate from template
./lightsctl.sh generate-from-template youtube-studio --preview
./lightsctl.sh generate-from-template party --add-to-workspace
./lightsctl.sh generate-from-template warm-white --output scenes/warm.xml
```

Available templates:
- `youtube-studio` - Bright neutral white for video recording
- `party` - Vibrant alternating colors with fast transitions
- `ambient` - Soft warm glow at low intensity
- `spotlight` - Single fixture at full, others off
- `work-light` - Bright neutral white for task lighting
- `warm-white` - Warm white (2700K-3000K color temperature)
- `cool-white` - Cool white (5000K-6500K color temperature)

**Configuration:**
Add to your `.env` file:
```bash
AI_PROVIDER=anthropic          # anthropic, openai, or ollama
AI_API_KEY=sk-ant-...          # Your API key (not needed for ollama)
AI_MODEL=claude-sonnet-4-6
AI_SCENE_STYLE=complete        # Default style
AI_SCENE_VARIATIONS=1          # Default number of variations
```

See [docs/AI_SCENE_GENERATION.md](AI_SCENE_GENERATION.md) for complete documentation.

---
## Fixture Groups/Zones

Organize fixtures into named groups for easier control and management.

```bash
# Create groups
./lightsctl.sh group-create "key-lights" "0,3" "Main key lights"
./lightsctl.sh group-create "fill-lights" "4,5" "Fill and background"

# List all groups
./lightsctl.sh group-list

# Apply template to specific group
./lightsctl.sh group-template "key-lights" warm-white --add-to-workspace

# Generate scene for specific group
./lightsctl.sh group-scene "fill-lights" "soft blue ambient" --preview
```

**Features:**
- Name and organize fixtures into logical groups
- Control groups independently
- Apply templates to specific groups
- Generate AI scenes for specific groups only
- Persistent storage in `~/.qlcplus/fixture_groups.json`

**Common Use Cases:**
- Three-point lighting: "key", "fill", "back"
- Zones: "stage-left", "stage-right", "audience"
- Function: "overhead", "floor", "accent"
- Color: "rgb-pars", "white-spots"

**QLC+ Workspace Integration:**
```bash
# Import groups from QLC+ workspace
./lightsctl.sh group-import

# Export groups back to a QLC+ workspace; --deploy uploads it as a NEW
# workspace ("groups-export" or "<file>-groups") and leaves the active one alone
./lightsctl.sh group-export --deploy
```

Groups are bidirectionally synced with QLC+ workspace, making them visible in QLC+'s UI and usable in Virtual Console!
