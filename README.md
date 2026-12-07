# Raspberry Pi Studio Lighting Controller

> Headless Raspberry Pi lighting controller for studio environments. Control
> DMX fixtures from any device on your network via QLC+'s web interface, the
> phone-first control UI at port `5000`, natural-language voice/chat commands
> powered by OpenAI / Anthropic / Ollama, **or any MCP-compatible LLM agent
> over the Streamable HTTP MCP server at port `5001`**.

**Core Stack:** QLC+ • ENTTEC DMX USB Pro • Raspberry Pi OS • Flask Control Server • MCP Server

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

---

## 📋 Table of Contents

- [Quick Start](#-quick-start)
  - [Need help setting it up?](#need-help-setting-it-up)
- [System Architecture](#-system-architecture)
- [Hardware Requirements](#-hardware-requirements)
- [Command Reference](#-command-reference)
- [Workflow Examples](#-workflow-examples)
- [Configuration](#-configuration)
- [Natural Language Control](#-natural-language-control-beta)
- [MCP Server (LLM Agent Access)](#-mcp-server-llm-agent-access)
- [Fixture Groups / Zones](#-fixture-groupszones)
- [Customization & Branding](#-customization--branding)
- [Tailscale (Remote Access)](#-tailscale-remote-access)
- [Project Structure](#-project-structure)
- [Troubleshooting](#-troubleshooting)

For the deeper internals of the natural-language control layer and the
single-WebSocket QLC+ bridge, see
[docs/CONTROL_SERVER_ARCHITECTURE.md](docs/CONTROL_SERVER_ARCHITECTURE.md).
For the MCP server (LLM agent access), see [docs/MCP_SERVER.md](docs/MCP_SERVER.md).
For remote access via Tailscale, see [docs/TAILSCALE.md](docs/TAILSCALE.md).
For branding and customization, see [docs/CUSTOMIZATION.md](docs/CUSTOMIZATION.md).
To make the lights follow music from a USB mic, see [docs/AUDIO_REACTIVE.md](docs/AUDIO_REACTIVE.md).
To control the lights from TouchOSC or QLab, see [docs/OSC.md](docs/OSC.md).
To watch a timeline on a virtual rig (2D or 3D) without touching the lights, see [docs/VIRTUAL_RIG_PREVIEW.md](docs/VIRTUAL_RIG_PREVIEW.md).
To propose timeline cues from a song's beats, kicks, snares, hats, builds and drops, see [docs/AUDIO_CUE_SUGGESTIONS.md](docs/AUDIO_CUE_SUGGESTIONS.md).

---

## 🚀 Quick Start

### 1. Prepare SD Card

Download [Raspberry Pi Imager](https://www.raspberrypi.com/software/) and configure:

| Setting       | Value              |
| ------------- | ------------------ |
| OS            | Raspberry Pi OS Lite (64-bit for Pi 4, 32-bit for Pi 3) |
| Hostname      | `lights`           |
| Enable SSH    | Yes                |
| Username      | `pi`               |
| WiFi          | Your network       |

> ⚠️ **Important:** 
> - Hostname must match `PI_HOSTNAME` in `.env` for mDNS to work
> - Use 64-bit OS for Pi 4, 32-bit OS for Pi 3 (better performance on older hardware)

### 2. Configure Environment

```bash
cp .env.example .env
# Edit .env with your settings
```

### 3. Provision Pi

```bash
# Full setup (recommended for new Pi)
# The script will prompt for Pi model (3 or 4) and apply appropriate optimizations
WIFI1_SSID="SetupNet" WIFI1_PSK="setup-pass" \
WIFI2_SSID="StudioNet" WIFI2_PSK="studio-pass" \
./lightsctl.sh setup-full

# Or specify Pi model explicitly to skip prompt
PI_MODEL=3 WIFI1_SSID="SetupNet" WIFI1_PSK="setup-pass" \
WIFI2_SSID="StudioNet" WIFI2_PSK="studio-pass" \
./lightsctl.sh setup-full

# Verify installation
./lightsctl.sh doctor
./lightsctl.sh test-dmx
```

### 4. Set Up HTTPS (Optional but Recommended)

```bash
# One-command SSL setup with locally-trusted certificates
./lightsctl.sh setup-ssl

# Access via HTTPS with no browser warnings
# https://lights.local/      → Landing page
# https://lights.local/qlc/  → QLC+ interface
```

### 5. Access Web UI

```bash
./lightsctl.sh open-web
# Opens http://lights.local:9999 (or https://lights.local/qlc/ if SSL configured)
```

### Need help setting it up?

Want help getting lights-pi running in your space? I offer personalized
setup, installation and consulting: planning the rig and what to buy,
getting it running on your Pi with your fixtures patched, and help
afterwards. See [griffen.codes/consulting](https://griffen.codes/consulting/).
The software stays free and MIT-licensed either way.

---

## 🏗️ System Architecture

```
   Browser / phone / voice    MCP-aware LLM agents     ┌─────────── AI providers ──────────┐
              │              (Claude Desktop, etc.)    │  OpenAI • Anthropic • Ollama (local) │
              │  WiFi / HTTPS        │                 └─────────────┬─────────────────────┘
              ▼                      ▼                               │
       Raspberry Pi                                                  │
   ┌─────────────────────────────┐  ┌──────────────────────────┐     │
   │ nginx (80/443, optional)    │  │ MCP server (port 5001)   │     │
   │ landing page + reverse proxy│  │  Streamable HTTP @ /mcp  │     │
   └──────────┬──────────────────┘  └───────────┬──────────────┘     │
              │                                 │ HTTP               │
   ┌──────────▼─────────────────────────────────▼──┐  HTTP+WebSocket │
   │ Flask control server (port 5000)              │◄────────────────┘
   │  • AI chat → DMX                              │
   │  • Live virtual console                       │
   │  • Fixture groups                             │
   │  • .qxf-aware channels                        │
   │  • /api/action structured dispatch (for MCP)  │
   └──────────┬────────────────────────────────────┘
              │ persistent WebSocket
              ▼
   ┌──────────────────────────┐
   │ QLC+ headless (port 9999)│
   │  + .qxf fixture defs     │
   └──────────┬───────────────┘
              │ USB
              ▼
       ENTTEC DMX USB Pro
              │  DMX
              ▼
        DMX Fixtures (rig)
```

<details>
<summary><b>Software Stack</b></summary>

| Software | Purpose |
| -------- | ------- |
| Raspberry Pi OS Lite (Bookworm or Trixie; the reference Pi runs Trixie with Python 3.13) | Lightweight OS |
| QLC+ 4.14.x | Lighting control engine + DMX output |
| `lighting-control` (Flask + Flask-SocketIO, run by gunicorn with one eventlet worker) | Custom control server (port 5000): AI chat, live UI, group/fixture API, `.qxf`-derived channel labels |
| `lighting-mcp` (FastMCP + httpx) | MCP server (port 5001): Streamable HTTP endpoint exposing lights as tools/resources to LLM agents — see [MCP_SERVER.md](docs/MCP_SERVER.md) |
| `websockets` (Python) | Single persistent QLC+ WebSocket on a dedicated asyncio loop — see [CONTROL_SERVER_ARCHITECTURE.md](docs/CONTROL_SERVER_ARCHITECTURE.md) |
| Avahi | mDNS (`lights.local`) |
| nginx | Landing page + SSL reverse proxy |
| stunnel4 (optional) | SSL/TLS termination alternative |
| ufw | Firewall |
| systemd | Service management (`qlcplus-web.service`, `lighting-control.service`, `lighting-mcp.service`) |

</details>

---

## 🔧 Hardware Requirements

| Device                          | Purpose                          |
| ------------------------------- | -------------------------------- |
| Raspberry Pi 3B+ or 4           | Lighting controller host         |
| MicroSD Card (16–32 GB)         | OS and configuration             |
| ENTTEC DMX USB Pro              | USB → DMX interface              |
| DMX fixtures                    | Any QLC+-compatible fixture      |
| Wireless DMX system (optional)  | Cable-free fixture control       |
| DMX cables (110 Ω)              | Daisy-chaining wired fixtures    |

> **Note:** Pi 3 is supported with automatic performance optimizations. Pi 4 is recommended for larger setups with many fixtures.

---

## 📚 Command Reference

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
add-key [pubkey]              # Install local SSH public key on the Pi
disable-password-auth         # Disable SSH password login (run add-key first)
static-ip <ip/prefix> <gw>   # Set a static IP on the active wlan0 profile
update                        # apt update && apt upgrade on the Pi
update-qlc                    # Install lights-pi's fixed QLC+ build and restart it
```

**What `setup` does:**
- Detects or prompts for Pi model (3 or 4)
- Sets hostname and installs required packages
- Configures dual WiFi (studio network takes priority)
- Installs QLC+ with automatic retry on network hiccups
- Creates and enables `qlcplus-web.service` with headless Qt
- Adds Pi user to `dialout` group for ENTTEC USB access
- Configures persistent systemd journal logs
- **Pi 3 only:** Applies performance optimizations (see below)

**Pi 3 Performance Optimizations:**
When Pi 3 is detected or selected, the following optimizations are automatically applied:
- Reduces GPU memory to 16MB (more RAM for QLC+)
- Disables Bluetooth (saves CPU and memory)
- Disables HDMI output (saves power)
- Increases swap to 512MB (better for low memory)
- Limits journal size to 500MB (weeks of history)
- Sets CPU governor to performance mode (better for real-time lighting)
- Disables unnecessary services

> **Note:** A reboot is recommended after setup to apply all Pi 3 optimizations.

**What `harden` does:**
- Installs `ufw` and opens only SSH (22) and QLC+ web port
- Configures unattended security upgrades
- Enables hardware watchdog (auto-reboots on kernel hang)
- Creates udev rule so ENTTEC always appears at `/dev/dmx0`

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
deploy-workspace <file.qxw>   # Upload workspace to Pi and restart service
pull-workspace [output.qxw]   # Download current workspace from Pi
list-fixtures                 # Show installed fixture definitions
install-fixture <file.qxf>    # Upload and install custom fixture definition
test-dmx                      # Verify ENTTEC USB and DMX output capability
open-web                      # Open the web UI in the default browser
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
   - Landing page only (QLC+ stays on port 9999)

</details>

<details>
<summary><b>🌐 Landing Page Commands</b></summary>

```bash
landing-setup                 # Install nginx and deploy the landing page (first time)
landing-deploy                # Push updated landing/index.html (no nginx reinstall)
```

Serves a simple branded page at `http://lights.local` (or `https://lights.local` if SSL configured) with a button linking to the QLC+ web UI.

**Customization:**
Set these variables in `.env` to customize the landing page:
- `LANDING_TITLE` - Browser title
- `LANDING_STUDIO_NAME` - Studio name displayed
- `LANDING_SUBTITLE` - Subtitle text
- `LANDING_BUTTON_TEXT` - Button text
- `LANDING_FOOTER_TEXT` - Footer text
- `QLC_URL` - Button destination (e.g., `https://lights.local/qlc/` or `http://lights.local:9999/`)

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

## 💼 Workflow Examples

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

A few related gotchas worth knowing:

- **MCP server installs separately.** `./lightsctl.sh mcp-install` is not
  part of initial provisioning. Until you run it, Pi-health will report
  `lighting-mcp: not_installed` (post-v2.13.1). See [docs/MCP_SERVER.md](docs/MCP_SERVER.md).
- **Hard-refresh the browser after deploy.** ⌘⇧R (macOS) or Ctrl⇧R (Win/Linux)
  to bust the cached CSS/JS — otherwise you'll keep seeing the old UI even
  after the service restarts.
- **Don't edit `.env` on the workstation expecting it to deploy.** `deploy.sh`
  excludes `.env` so production secrets on the Pi aren't clobbered. Edit it
  on the Pi directly (`./lightsctl.sh ssh`, then `nano ~/control-server/.env`).

---

## ⚙️ Configuration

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
| `SSH_KEY`               | _(none)_                 | Path to SSH private key              |
| `BACKUP_STORAGE`        | `./backups`              | Local backup destination             |
| `SSL_CERT`              | `certs/qlc.crt`          | TLS certificate for ssl-proxy        |
| `SSL_KEY`               | `certs/qlc.key`          | TLS private key for ssl-proxy        |
| `QLC_URL`               | `http://lights.local:9999/` | Landing page button destination   |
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
| `AI_PROVIDER_FAILOVER`  | _(none)_                 | Comma-separated provider order to try on failure, e.g. `anthropic,openai` |
| `AI_SCENE_STYLE`        | `complete`               | Default scene style                  |
| `AI_SCENE_VARIATIONS`   | `1`                      | Default number of variations         |
| `LIGHTS_PASSWORD`       | _(none)_                 | Shared login password. Unset = open mode (no auth) |
| `FLASK_SECRET_KEY`      | _(random per restart)_   | Session-signing key — set this alongside `LIGHTS_PASSWORD` so restarts don't log everyone out |
| `BRAND_NAME`            | `Lights Pi`              | Install name in the header, tab title and installed app (Pi `.env`) |
| `BRAND_SHORT_NAME`      | _(derived)_              | Home-screen label, 12 characters max (Pi `.env`) |
| `BRAND_ACCENT`          | `#ff6a1f`                | Action colour as a hex value (Pi `.env`) |
| `BOOT_RESTORE`          | `1`                      | Put the last look back after a cold boot; `0` disables (Pi `.env`) |
| `QLC_WATCHDOG`          | `1`                      | Watch the QLC+ link and report it in the Check tab; `0` disables (Pi `.env`) |
| `QLC_AUTO_RESTART`      | `1`                      | Let the watchdog restart a wedged QLC+; `0` reports only (Pi `.env`) |
| `RF_HISTORY_INTERVAL_S` | `900`                    | Seconds between RF scans kept as history; `0` disables (Pi `.env`) |
| `QLC_HOST`              | `localhost`              | Host of the QLC+ web socket; the port is `QLC_PORT` (Pi `.env`) |
| `QLC_WORKSPACE`         | _(studio workspace)_     | Path to the `.qxw` workspace to use (Pi `.env`) |
| `QLC_FIXTURE_DIR`       | _(none)_                 | Extra directory searched for `.qxf` fixture definitions (Pi `.env`) |
| `MOCK_DMX_PERSIST`      | `0`                      | With `MOCK_DMX=1`, keep the scratch workspace between runs (Pi `.env`) |
| `CONTROL_TLS_PORT`      | `5443`                   | HTTPS port added to the allowed origins for `tailscale-https` (Pi `.env`) |

The control server reads its own settings (`AI_*`, `LIGHTS_PASSWORD`,
`BRAND_*`, `MOCK_DMX`, `OSC_*`, `CHAT_DB_PATH`, ...) from
`~/control-server/.env` on the Pi. See [docs/CUSTOMIZATION.md](docs/CUSTOMIZATION.md)
for branding.

> **Note:** Use `PI_HOSTNAME`, not `HOSTNAME` — the latter is a macOS shell builtin that will silently override your value.

</details>

### Authentication

By default the control server is **open** — anyone on the network (or
Tailscale tailnet, or Funnel) can drive the rig. Set `LIGHTS_PASSWORD` in
`.env` to require a login:

```bash
LIGHTS_PASSWORD=some-shared-secret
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
  [MCP_SERVER.md](docs/MCP_SERVER.md#auth).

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

### Landing Page Button URL

Control where the landing page button links by setting `QLC_URL` in `.env`:

```bash
# For SSL reverse proxy (after running setup-ssl)
QLC_URL=https://lights.local/qlc/

# For direct port access
QLC_URL=http://lights.local:9999/
```

Then redeploy the landing page:
```bash
./lightsctl.sh landing-deploy
```

---

## 🔌 Hardware Setup

### Connecting ENTTEC DMX USB Pro

Plug into the Pi, then verify detection:

```bash
./lightsctl.sh test-dmx    # Comprehensive DMX hardware check
./lightsctl.sh lsusb       # Expect: FTDI DMX USB PRO
./lightsctl.sh health      # Confirms service + web UI + USB all green
```

After `harden` is run, the device gets a stable symlink at `/dev/dmx0` via udev, so QLC+ always finds it regardless of which USB port it's in.

---

## 🎛️ Fixture & Workspace Management

### Managing Fixtures

```bash
# List installed fixture definitions
./lightsctl.sh list-fixtures

# Install a custom fixture definition
./lightsctl.sh install-fixture path/to/custom-fixture.qxf
```

### Managing Workspaces

Access the QLC+ designer at `http://lights.local:9999` to configure fixtures, DMX addresses, and workspace layout.

```bash
# Deploy workspace to Pi
./lightsctl.sh deploy-workspace workspaces/studio.qxw

# Pull current workspace from Pi (after making changes in web UI)
./lightsctl.sh pull-workspace workspaces/studio-updated.qxw
```

### Backups

```bash
# Create backup
./lightsctl.sh backup

# Restore from backup
./lightsctl.sh restore backups/qlcplus-backup-20260305T203838Z.tar.gz

# List available backups
ls -lh backups/
```

Backups include `.config/qlcplus` and `.qlcplus` directories from the Pi.

---

## 🎨 Customization & Branding

Each install can carry its own name, accent colour, logo and extra CSS
without editing tracked files. See [docs/CUSTOMIZATION.md](docs/CUSTOMIZATION.md)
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
`BeatGenerator` and `Palette` elements. See [docs/CUSTOMIZATION.md](docs/CUSTOMIZATION.md#qlc-workspace)
for details.

---

## 🌐 Tailscale (Remote Access)

[Tailscale](https://tailscale.com) gives you secure remote access to the Pi
from anywhere — no port forwarding or dynamic DNS required.
See [docs/TAILSCALE.md](docs/TAILSCALE.md) for the full setup guide.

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
| QLC+ Web UI | `http://lights.<tailnet>.ts.net:9999` |
| Control Server | `http://lights.<tailnet>.ts.net:5000` |
| MCP Server | `http://lights.<tailnet>.ts.net:5001` |

Tailscale bypasses `ufw` rules via the `tailscale0` interface — your local
firewall config remains unchanged.

---

## 📁 Project Structure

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
│   │   ├── ai_scene.sh       # AI scene-generation prompts and API calls
│   │   ├── ai_scene_mock.sh  # Mock generator for offline testing
│   │   ├── backup.sh         # Backup/restore and system updates
│   │   ├── extract_fixtures.py # Enriched fixture JSON for AI prompts (.qxf-aware)
│   │   ├── fixture_groups.sh  # Group CRUD + group-scoped scene generation
│   │   ├── network.sh        # Network scanning and Pi discovery
│   │   ├── qlc.sh            # QLC+ operations (workspace, fixtures, DMX)
│   │   ├── scene_templates.sh # Pre-defined template generation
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

## 🔧 Troubleshooting

### Quick Diagnostics

```bash
./lightsctl.sh doctor      # Full health check with recommendations
./lightsctl.sh validate    # Pre-flight validation
./lightsctl.sh diagnose    # Detailed diagnostic dump
```

<details>
<summary><b>ENTTEC not detected</b></summary>

```bash
./lightsctl.sh test-dmx    # Comprehensive DMX hardware check
./lightsctl.sh lsusb       # Verify USB device detection
./lightsctl.sh health      # Check overall system status
```

If `harden` has been run, the device should appear at `/dev/dmx0` — replug it to trigger the udev rule. If the Pi user can't access the device, confirm they are in the `dialout` group:

```bash
./lightsctl.sh ssh
groups $USER   # should include dialout
```

A logout/login (or reboot) is required for group changes to take effect.

</details>

<details>
<summary><b>QLC+ service fails to start</b></summary>

```bash
./lightsctl.sh logs        # View recent logs
./lightsctl.sh logs-errors # Filter for errors only
```

If logs show Qt platform errors, run `./lightsctl.sh qlc-headless` to apply the `QT_QPA_PLATFORM=minimal` drop-in. The service has a crash loop guard (`StartLimitBurst=5` in 60 s) — if it keeps restarting, check `logs` for the root cause before it stops trying.

</details>

<details>
<summary><b>Performance Issues</b></summary>

Monitor system performance:
```bash
./lightsctl.sh perf 30     # Real-time monitoring for 30 seconds
./lightsctl.sh benchmark   # Run performance tests
```

</details>

<details>
<summary><b>QLC+ web interface hangs or doesn't respond</b></summary>

If the web interface connects but never loads (spinning wheel), the service may have the `--operate` flag enabled which causes it to hang:

```bash
./lightsctl.sh ssh
sudo sed -i 's/--operate//' /etc/systemd/system/qlcplus-web.service
sudo systemctl daemon-reload
sudo systemctl restart qlcplus-web
```

The `--operate` flag puts QLC+ into operate mode immediately, which can make the web interface unresponsive. Remove it to allow normal web UI access.

</details>

<details>
<summary><b>HTTPS not working or certificate warnings</b></summary>

**If using mkcert:**
```bash
# Reinstall the local CA
mkcert -install

# Regenerate certificates
rm certs/qlc.crt certs/qlc.key
./lightsctl.sh gen-cert-mkcert
./lightsctl.sh ssl-nginx
```

**If using self-signed certificates:**
Browser warnings are expected. Click "Advanced" and "Proceed to lights.local" to accept the certificate.

**Check nginx configuration:**
```bash
./lightsctl.sh ssh
sudo nginx -t                          # Test config syntax
sudo systemctl status nginx            # Check if nginx is running
sudo tail -f /var/log/nginx/error.log  # View error logs
```

**Verify certificate files:**
```bash
./lightsctl.sh ssh
ls -la /etc/ssl/qlc/
openssl x509 -in /etc/ssl/qlc/qlc.crt -text -noout  # View cert details
```

</details>

<details>
<summary><b>Reverse proxy /qlc/ path not working</b></summary>

Check nginx configuration and logs:
```bash
./lightsctl.sh ssh
cat /etc/nginx/sites-available/lights   # View config
sudo nginx -t                            # Test config
sudo systemctl reload nginx              # Reload config
sudo tail -f /var/log/nginx/error.log   # Watch for errors
```

Verify QLC+ is running and accessible locally:
```bash
./lightsctl.sh ssh
curl -I http://127.0.0.1:9999/          # Should connect
sudo systemctl status qlcplus-web       # Check service status
```

</details>

<details>
<summary><b>Web UI connects but browser hangs</b></summary>

If the port is open (TCP connects) but the browser never loads a page, the QLC+ web server thread has stalled:

```bash
./lightsctl.sh restart
```

The service recovers cleanly on restart. If it keeps stalling, check `./lightsctl.sh logs-errors` for errors.

</details>

<details>
<summary><b>Can't find Pi on network</b></summary>

```bash
./lightsctl.sh scan        # Scan for Pi devices on network
./lightsctl.sh check       # Test connectivity to configured host
```

Ensure the Pi is powered on, connected to the same network, and that the hostname in `.env` matches what was set during SD card preparation.

</details>

<details>
<summary><b>WiFi keeps dropping or Pi unreachable at studio</b></summary>

**Quick diagnosis:**
```bash
./lightsctl.sh wifi-test       # End-to-end connectivity check
./lightsctl.sh wifi-diagnose   # Full WiFi diagnostics
```

**Common fixes:**
1. **Install the WiFi watchdog** for automatic recovery:
   ```bash
   ./lightsctl.sh wifi-watchdog-install
   ```
2. **Add all network band variants** (2.4GHz and 5GHz):
   ```bash
   ./lightsctl.sh wifi-add-network "StudioNet-2G" "password" 30
   ./lightsctl.sh wifi-add-network "StudioNet-5G" "password" 40
   ```
3. **Set connection priorities** so preferred networks connect first:
   ```bash
   # Higher number = higher priority
   ssh pi@lights.local sudo nmcli connection modify "MyNetwork" connection.autoconnect-priority 100
   ```
4. **SSH "Too many authentication failures"** — if your SSH agent has many keys loaded, add `IdentitiesOnly yes` to `~/.ssh/config`:
   ```
   Host lights.local
     User pi
     IdentityFile ~/.ssh/id_rsa
     IdentitiesOnly yes
   ```

**Check watchdog logs:**
```bash
./lightsctl.sh wifi-watchdog-logs
```

</details>

<details>
<summary><b>Lights not responding</b></summary>

- Confirm universe output is enabled in QLC+ under **Inputs/Outputs**
- Confirm ENTTEC is selected as the output plugin for the correct universe
- Verify fixture DMX addresses match their DIP switch or menu settings
- If using wireless DMX, confirm the transmitter is in **Transmit** mode and channels match

</details>

<details>
<summary><b>DNS fails during setup</b></summary>

`pi_lights_setup.sh` automatically waits up to 60 s for DNS to recover after WiFi reconfiguration and injects `nameserver 1.1.1.1` if still failing. To fix manually on the Pi:

```bash
echo 'nameserver 1.1.1.1' | sudo tee -a /etc/resolv.conf
sudo apt-get update
```

</details>

<details>
<summary><b>Network interface commands not found</b></summary>

Raspberry Pi OS Lite does not include `ifup`/`ifdown` or the `networking` systemd unit. On Bookworm and newer, Wi-Fi is managed by NetworkManager (`dhcpcd` and `wpa_supplicant@wlan0` are not used). Use instead:

```bash
sudo nmcli device disconnect wlan0 && sudo nmcli device connect wlan0
# or, heavier:
sudo systemctl restart NetworkManager
```

Do **not** add networks with `wpa_cli` or by editing `/etc/wpa_supplicant/wpa_supplicant.conf`: NetworkManager ignores that file, and `wpa_cli` changes connect immediately but are gone after a reboot. Use `./lightsctl.sh wifi-add-network` (or `nmcli`) — see [docs/WIFI_RELIABILITY.md](docs/WIFI_RELIABILITY.md).

</details>

<details>
<summary><b>Lights stop responding until QLC+ is restarted</b></summary>

QLC+ 4.14.1, the version in Debian and Raspberry Pi OS trixie, stops
accepting web connections after its 30th. Scenes then fail with "via
WebSocket" errors until `qlcplus-web` restarts. Setup installs a fixed
4.14.4 build; to upgrade a Pi set up earlier:

```bash
./lightsctl.sh update-qlc
```

Pi-health shows the installed QLC+ version and warns when it lacks the fix.
See [docs/CUSTOMIZATION.md](docs/CUSTOMIZATION.md#qlc-version).

</details>

<details>
<summary><b>QLC+ web UI loads blank (no fixtures or scenes)</b></summary>

This usually means the workspace file is in QLC+ 5.x format but the Pi runs
QLC+ 4.14. Check the version:

```bash
ssh pi@lights.local "head -10 ~/.qlcplus/default.qxw"
```

If you see `<Version>5.x.x</Version>`, the workspace needs converting:
1. Change `<Version>` to `4.14.1`
2. Remove `<BeatGenerator>` elements
3. Remove `<Palette>` elements
4. Ensure `<SimpleDesk><Engine/></SimpleDesk>` exists before `</Workspace>`

See [docs/CUSTOMIZATION.md](docs/CUSTOMIZATION.md#qlc-workspace) for full details.

Also verify autostart.qxw is a **real file** (not a symlink — QLC+ 4.14
ignores symlinks):

```bash
ssh pi@lights.local "ls -la ~/.qlcplus/autostart.qxw"
# Should show a regular file, not a symlink (l→)
```

</details>

<details>
<summary><b>USB DMX device keeps disconnecting</b></summary>

Check kernel messages for the FTDI driver:

```bash
ssh pi@lights.local "dmesg | grep -i ftdi | tail -10"
```

**If ttyUSB0 disconnects when QLC+ starts**: This is normal. QLC+'s DMX USB
plugin uses libftdi which detaches the kernel `ftdi_sio` driver to talk to the
chip directly. The device disappearing from `/dev/ttyUSB*` is expected when
QLC+ has the output active.

**If ttyUSB0 drops randomly (Pi 3 power issue)**: Reset the USB port via sysfs:

```bash
# Find the USB device path
ssh pi@lights.local "grep -l 0403 /sys/bus/usb/devices/*/idVendor"
# Reset it (replace 1-1.2 with your path)
ssh pi@lights.local "sudo sh -c 'echo 0 > /sys/bus/usb/devices/1-1.2/authorized && sleep 1 && echo 1 > /sys/bus/usb/devices/1-1.2/authorized'"
```

Ensure the udev rule for raw USB access is in place:

```bash
# /etc/udev/rules.d/98-ftdi-dmx.rules
SUBSYSTEM=="usb", ATTR{idVendor}=="0403", ATTR{idProduct}=="6001", MODE="0666", GROUP="plugdev"
```

</details>

---

## 🚀 Roadmap

The live backlog is in [GitHub issues](https://github.com/gfargo/lights-pi/issues);
[docs/ROADMAP.md](docs/ROADMAP.md) summarises what has shipped and what is open.

For detailed information on AI scene generation, see [docs/AI_SCENE_GENERATION.md](docs/AI_SCENE_GENERATION.md).
For the control server architecture, see [docs/CONTROL_SERVER_ARCHITECTURE.md](docs/CONTROL_SERVER_ARCHITECTURE.md).
For WiFi reliability and troubleshooting, see [docs/WIFI_RELIABILITY.md](docs/WIFI_RELIABILITY.md).
For remote access setup, see [docs/TAILSCALE.md](docs/TAILSCALE.md).
For branding and customization, see [docs/CUSTOMIZATION.md](docs/CUSTOMIZATION.md).
To make the lights follow music from a USB mic, see [docs/AUDIO_REACTIVE.md](docs/AUDIO_REACTIVE.md).
To control the lights from TouchOSC or QLab, see [docs/OSC.md](docs/OSC.md).
To watch a timeline on a virtual rig (2D or 3D) without touching the lights, see [docs/VIRTUAL_RIG_PREVIEW.md](docs/VIRTUAL_RIG_PREVIEW.md).
To propose timeline cues from a song's beats, kicks, snares, hats, builds and drops, see [docs/AUDIO_CUE_SUGGESTIONS.md](docs/AUDIO_CUE_SUGGESTIONS.md).

---

## 🤖 AI Scene Generation (Beta)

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

See [docs/AI_SCENE_GENERATION.md](docs/AI_SCENE_GENERATION.md) for complete documentation.

---

## 🆕 Recent Releases

The [GitHub releases page](https://github.com/gfargo/lights-pi/releases) is
the source of truth. Recent highlights:

**v2.35.3 — Fixes.** Audio react no longer blocks the restore after a QLC+
restart. Palette row actions get icons, and icon-only buttons show tooltips on
hover.

**v2.35.2 — Level editor follows a rename.** Renaming the palette or scene the
level editor has open keeps the editor, its Save and the URL on the new name.

**v2.35.1 — Timelines run to the end of their song.** A run lasts until its last
cue or the end of its song, whichever is later, instead of stopping at the last
cue.

**v2.35.0 — Running a show.** A cue stack can run whole timelines, so one
stack holds the show's running order, and **♪ Music** in Show mode plays each
song in step with the lights. The Show tab gets toasts and URLs that reopen the
open timeline, cue stack or level editor. Pickers refresh their colours and
lists when opened. The look now comes back after a QLC+ restart with an effect
running, and effect stops behave in preview and jumps.

**v2.34.0 — Rehearsal tools.** Show mode lists every upcoming cue with
times, countdown and notes, and only that list scrolls. During a run, **M**
drops a rehearsal mark with an optional note, and the marks become a to-do
list on the timeline. Timeline cues take notes. **♪ With music** plays the
song in the browser while the cues run on the rig. Also new: a grand master
and live colour tints on the Console, edge-drag re-timing, fixture-by-fixture
look editing, and stage order and names in every fixture list.

**v2.33.2 — Live colours in the Test DMX group picker.** Check's Test DMX
group picker shows each group's lights in their live colours, so you can see
which lights a sweep will hit and check the look came back afterwards.

**v2.33.1 — Live colours in the Kelvin and strobe pickers.** The Tools
tab's white balance and strobe group pickers show each group's lights in
their live colours, one chip per fixture, so you can see which lights a
change hits before you apply it.

**v2.33.0 — Jump links, and the transmitter setting moves to Settings.**
Check and Settings have a row of jump links at the top, one per panel, that
stays in view while you scroll. The RF transmitter channel is now set under
**Settings → Wireless DMX transmitter**; Check's RF scan shows the saved
channel with a link to change it.

**v2.32.0 — Check and Settings.** Workspaces, OSC, AI models and Chat tools
moved to a new **Settings** tab, and Diagnostics is now **Check**. The
Self-test panel is gone: each pre-show tile opens its own deeper test. Effect,
chase, scene and palette pickers that still lacked colour swatches now show
them.

**v2.31.1 — Newer OpenAI models for Ask AI.** OpenAI's GPT-5 and GPT-6
models (`gpt-6-luna`, `gpt-6.1-terra`) now work with Ask AI and Chat;
before, every request to them failed. When OpenAI refuses a request, the
error now says why.

**v2.31.0 — On the beat.** Effects on audio or tap speed follow a beat
clock locked to where the beats fall, so they pulse on the beat instead of
drifting through it. Song analysis finds bars and 4-bar phrases, and Suggest
cues can place cues on any of them. Select a timeline cue and **Ask AI** to
change it: you see the proposed change before applying it, and one undo
reverts it. Scene, palette and chase pickers show their colours, and strobes
now flash every light, not just fixtures with a strobe channel.

**v2.30.0 — Song sections and vibrate.** Suggest cues finds where the
sound itself changes (brighter, bass in, busier), not just where it gets
louder. It estimates tempo section by section, and **Snap to the music**
moves a cue to the strongest moment nearby. Audio react's flash gains a **vibrate**
fade: each hit flickers as it fades back to the look underneath, longer
and deeper for harder hits, optionally using the strobe channel.

**v2.29.0 — Programming to the song.** The cue list timeline works like a
DAW: Space plays and pauses (the virtual rig and song, or a cue list already
running), the keyboard steps through cues and moves them, and ⌘/Ctrl Z undoes
any edit, back past a save. Cues can start and stop audio react, and MCP
agents can attach a song to a cue list (the Pi works out the waveform), make
palettes in bulk, and generate a scene without applying it.

**v2.28.0 — System checks.** The Self-test panel and the pre-show check
now also cover the SD card (card errors since boot, a read-only root, a
test save), the clock (set from the network or not), and whether the show
has changed since its last snapshot. The panel adds the deployed version
against the latest release and a check of the device you're using. Fixed:
the group list and group-aimed looks read an old groups file after the
first group save.

**v2.27.0 — Self-test.** A new **Self-test** panel on the Diagnostics tab
and three new lines in the pre-show check. A **DMX read-back** writes test
levels to an unused channel and reads QLC+'s output back. **Response times**
track how fast QLC+ answers and how long the server pauses over the last
10 minutes. A **show data** scan finds cues that point at a deleted scene,
palette, effect or group, files that don't read, and fixtures sharing DMX
channels.

**v2.26.0 — Chat tools.** The in-app Chat now has the same 91 tools as
the MCP server, and a **Chat tools** setting on the Diagnostics tab picks
which it may use: **Operator** (the default: run the show, no deleting or
raw DMX), **Show builder** (everything) or your own set. The Show tab asks
the Pi for status far less often, and a cue moves to its new place as
soon as you type its number.

**v2.25.0 — Programming the show.** The Cue lists tab is now **Show**,
with hand-run cue stacks first: build one by tapping scenes in run order,
drag cues to reorder, or turn a timeline into a stack. A **virtual rig**
drawer plays timelines and stacks in 2D or 3D, with the song, without
touching the lights. **Suggest cues** finds the drops, builds and hits in
a song, and the new **Colour cycle** effect drifts through several colours
or palettes, in step or at random per fixture.

**v2.24.2 — Polish.** Over Tailscale HTTPS each device now has its own
login lockout, so one browser typing the wrong password no longer locks out
the MCP server. Names with "/" are refused when saving groups, cue lists,
cue stacks, effects and palettes, since they could never be opened again.

**v2.24.1 — Watchdog fix.** The QLC+ watchdog no longer polls QLC+'s web
port, which was wedging QLC+ within about 15 minutes; it now watches the
control server's own link and restarts QLC+ only when reconnecting fails.

**v2.24.0 — Hardening.** Fixes from a full audit. **Blackout stops
everything** (audio-react, chases, fades) and pauses running cue lists;
GO no longer dips when the console is open; fade cues don't delay the show;
data files survive a brown-out. Show mode's **Change stack** works,
**password mode works with MCP and chat**, and install scripts never
overwrite the Pi's `.env`.

**v2.23.0 — Show-day resilience.** After a restart mid-show the cue stack
comes back on the right cue, and show mode offers to **resume** running
effects and cue lists (paused where they were). **Blackout survives a
reboot.** The pre-show check counts **brown-outs** from the Pi's kernel log,
and a **QLC+ watchdog** spots QLC+ that has stopped taking connections.

**v2.22.0 — Building the show.** Scenes **crossfade** over their own fade-in
time (or one you pick), and you can **save the current look as a scene** or
update a scene from the rig. A **blind console** edits levels without
touching the rig. Cue list timelines get **fades, palette and effect cues**;
the cue stack editor starts and stops **effects**, and copies cues. **Show
mode runs cue lists** too, and saved effects can be edited.

**v2.21.0 — Show-ready.** A locked **Show mode** page for the iPad (big
GO, Blackout with hold-to-restore, a loud disconnect banner, screen kept
on, Bluetooth page-turner pedals). A **pre-show check** and one-step **show
snapshots**. Cue lists **pause, resume and start from any point**, and can
follow QLab's clock over OSC. **Palettes** that cues refer to, and
**effects** (dimmer waves, rainbows, colour fades) running on top of the look.

**v2.20.0 — Cue stacks.** Build numbered cues from scenes or the live
rig and take them one at a time with **GO**, each with its own fade,
fade-out, delay and follow. Fades run on the Pi, and GO and Back can come
from a MIDI pedal, OSC or an MCP agent. A new MIDI tab binds controls by
learning them, and the Console fits narrow phones.

**v2.19.0 — Cue timeline, bands to fixtures.** **Edit** on a cue list
opens a timeline: drag cues to re-time them, attach the track to see its
waveform, and scrub the ruler to preview any moment on the rig. A new audio
effect puts bass, mids and highs on their own fixtures. Floor-plan images up
to 8 MB upload, and `deploy.sh` now updates the MCP server too.

**v2.18.x — Stage plan, OSC panel, sound-reactive light.** A Stage tab draws
the room with every fixture in its live colour; pick fixtures and aim
commands at just those, add a floor-plan image, export it as a PNG. An OSC
panel with feedback to TouchOSC. Lights flash on kicks or snares and colour
follows loudness. Every Flask route and MCP tool is covered by integration
tests.

**v2.17.0 — Branded, thumb-first control UI.** `BRAND_NAME`,
`BRAND_SHORT_NAME` and `BRAND_ACCENT` name and colour each install; an
optional `static/theme.css` loads after the built-in styles and survives
deploys. Phones get a one-line header, a bottom tab bar (Scenes, Console,
Chat, Chases, More) and a full-width Blackout bar. Tabs were renamed: Quick
Commands is now Scenes, Virtual Console is Console, Quick Tools is Tools.

**v2.16.2 — QLC+ link can no longer freeze.** Fixes a wedge where every
scene change timed out under the eventlet worker; adds a self-healing
watchdog and link-health fields on `/healthz`.

**v2.16.0 — Multi-workspace switching, HTTPS over Tailscale.** Switch
between per-production workspaces; `lightsctl.sh tailscale-https install`
serves trusted HTTPS on `:5443`/`:9443`. The control server moved to
gunicorn + eventlet, CI added Python 3.13, and `deploy.sh` waits for
`/healthz`.

**v2.15.0 — MIDI and OSC backends.** MIDI and OSC listeners, cue-list
preview/waveform and stage-layout persistence (backend only; the matching
UI is still open).

**v2.14.x — Events, chat history, auth.** SSE event stream, server-side chat
history, and an optional shared password (`LIGHTS_PASSWORD`).

---

## 💬 Agentic Chat (v2.11+)

The web UI's **Chat** tab is a full Claude/ChatGPT-style conversation where
the LLM uses the same tools as MCP agents and can plan multi-step lighting
operations autonomously:

> *"Set up three-point lighting with tungsten key, daylight fill, magenta back, and save it as 'photoshoot'."*
>
> The agent calls `list_groups` (sees no groups yet) → `list_fixtures` → `create_group(key-lights)` → `create_group(fill-lights)` → `create_group(back-lights)` → `palette({...})` → `snapshot_scene('photoshoot')` → reports back.

Implementation lives server-side in `POST /api/chat` — runs an Anthropic
`tool_use` or OpenAI function-calling loop, dispatches tools via the same
endpoints the MCP server uses. Conversations are stored server-side in
SQLite (`~/.qlcplus/chat_history.db`), so they survive reloads and show up
across devices.

Set `AI_PROVIDER=anthropic` or `openai` in `.env` plus your `AI_API_KEY`.
Ollama tool-calling isn't supported yet — it varies too much by model.

**Choosing the Chat agent's tools (v2.26+).** Settings → **Chat tools**
sets which of the 94 MCP tools Chat can use, and the Chat tab shows the
active set ("Chat can use 59 tools · Operator", a link to the setting).

- **Operator** (the default): the safe show-time set. Run scenes, cue
  lists, cue stacks, chases, effects, palettes and audio; read anything.
  No deleting, no creating or editing show structure, no workspace
  switching, no raw DMX.
- **Show builder**: every tool, including create, update and delete for
  effects, palettes, cue stacks and cue lists.
- **Custom**: switch a whole section or single tools on or off. A tool added
  to the MCP catalog later starts on only if it is safe for operators.

With `LIGHTS_PASSWORD` set, `set_channel`, `batch_action`,
`load_workspace`, `delete_workspace`, `restore_show_snapshot` and
`get_logs` stay off whatever the setting says. The setting is saved in
`~/.qlcplus/chat_tools.json` and goes into show snapshots.

---

## 🎙️ Natural Language Control (Beta)

Control your lights in real-time using natural language commands via a web interface.

```bash
# Install control server
./lightsctl.sh control-install

# Access at http://lights.local:5000
```

**Features:**
- 🎤 Voice and text input
- 🤖 AI-powered command interpretation
- ⚡ Real-time lighting adjustments
- 📱 Works on any device

**Example Commands:**
- "Make it brighter"
- "Add more blue"
- "Party mode"
- "Warm sunset"
- "Fade to black over 5 seconds"

See [control-server/README.md](control-server/README.md) for complete documentation.

---

## 🤖 MCP Server (LLM Agent Access)

Expose the lighting rig as a [Model Context Protocol](https://modelcontextprotocol.io)
endpoint so any MCP-capable agent — Claude Desktop, ChatGPT, Cursor, custom
clients — can discover fixtures, scenes, and groups and issue commands without
hand-rolling REST integrations.

```bash
# Install the MCP server (sibling systemd service, port 5001)
./lightsctl.sh mcp-install

# Endpoint
# http://lights.local:5001/mcp     ← Streamable HTTP transport
```

**Architecture.** The MCP server is a thin FastMCP wrapper that calls the
control server's REST API over `localhost` — the Flask app remains the single
writer to QLC+, so the MCP process is stateless and crash-safe to restart.

```
LLM agent ──MCP/HTTP──▶  lighting-mcp.service ──HTTP──▶  lighting-control.service ──WS──▶  QLC+
                              :5001/mcp                       :5000                          :9999
```

**Tools exposed:**
- *Discovery:* `get_status`, `list_fixtures`, `get_fixture_channels`,
  `list_groups`, `list_scenes`, `list_templates`, `get_channel_values`
- *Actions:* `activate_scene`, `apply_template`, `adjust_brightness`,
  `adjust_color`, `color_temperature`, `palette`, `strobe`, `fade`,
  `generate_scene`, `set_channel`, `save_scene`, `snapshot_scene`,
  `blackout`, `batch_action`, `identify_fixture`
- *Group management:* `create_group`, `delete_group`, `update_group`,
  `add_fixtures_to_group`, `remove_fixtures_from_group`
- *Scene management:* `describe_scene`, `delete_scene`, `rename_scene`,
  `duplicate_scene`
- *Chase management:* `list_chases`, `describe_chase`, `create_chase`,
  `delete_chase`, `start_chase`, `stop_chase`
- *Cue lists (audio-synced shows):* `list_cue_lists`, `describe_cue_list`,
  `get_active_cue_lists`, `create_cue_list`, `update_cue_list`,
  `delete_cue_list`, `go_cue_list`, `stop_cue_list`
- *Workspaces:* `list_workspaces`, `get_current_workspace`, `load_workspace`,
  `create_workspace`, `delete_workspace`
- *Diagnostics:* `test_dmx`, `get_logs`, `get_system_info`
- *Resource:* `lights://workspace` — one-shot snapshot of fixtures, groups,
  scenes, templates, and status for LLM context

**Wire it up in Claude Desktop / Cursor:**
```json
{
  "mcpServers": {
    "qlc-lights": { "url": "http://lights.local:5001/mcp" }
  }
}
```

**Commands:**
```bash
./lightsctl.sh mcp-install     # install + enable + start
./lightsctl.sh mcp-status      # systemctl status
./lightsctl.sh mcp-logs        # journalctl -u lighting-mcp.service
./lightsctl.sh mcp-restart     # restart after config changes
./lightsctl.sh mcp-uninstall   # remove service + firewall rule
```

See [docs/MCP_SERVER.md](docs/MCP_SERVER.md) and [mcp-server/README.md](mcp-server/README.md) for the full tool/resource reference and auth hooks.

### Agent skill

[`skills/lights-pi/`](skills/lights-pi/SKILL.md) is an Agent Skill that teaches Claude Code,
Claude Desktop or any Agent-Skills-compatible client how to run the rig well: discovery
first, scenes vs live values, Kelvin, chases and cue lists, blackout as the safe stop, plus
setup, branding and troubleshooting. Install instructions are in
[skills/README.md](skills/README.md).

---

## 🎯 Fixture Groups/Zones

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

# Export groups back to QLC+ workspace
./lightsctl.sh group-export --deploy
```

Groups are bidirectionally synced with QLC+ workspace, making them visible in QLC+'s UI and usable in Virtual Console!

---

## 🧪 Tests

The control server ships a pytest suite for its pure-function helpers (time
parsing, CCT-to-RGB, palette / cue / strobe normalization, run-order
parsing), plus integration tests and an eventlet stress test. About 800
tests.

```bash
cd control-server
pip install -r requirements-dev.txt
pytest -v
```

CI runs the same suite on every PR via `.github/workflows/test.yml` —
ruff plus pytest on Python 3.11, 3.12 and 3.13 (the Pi runs 3.13), a syntax
check on both servers, `node --check` on the inline JS, a backup/restore
smoke test, and HTML tag-balance verification on the Flask template.

---

## 📄 License

MIT License - see [LICENSE](LICENSE) for details
