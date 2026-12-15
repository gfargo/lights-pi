# Troubleshooting

Fixes for the problems lights-pi installs actually hit. Start with `./lightsctl.sh doctor`. For day-to-day commands, see [OPERATIONS.md](OPERATIONS.md); for Wi-Fi drop-outs, [WIFI_RELIABILITY.md](WIFI_RELIABILITY.md).

### Quick Diagnostics

```bash
./lightsctl.sh doctor      # Full health check with recommendations
./lightsctl.sh validate    # Pre-flight validation
./lightsctl.sh diagnose    # Detailed diagnostic dump
```

### Support bundle: one file for a bug report

In the web UI, **Settings → Diagnostics → Download support bundle** makes a zip you can attach to an issue. It holds:

- recent logs of `lighting-control`, `qlcplus-web`, `lighting-mcp` and `dmx-monitor` (the newest 2,000 lines, at most 512 KB each);
- the last pre-show check since the server started, so run one in **Check** first;
- system information: versions, uptime, temperature, memory, disk, clock, and on a Pi the power and throttling history, SD card errors and boot history;
- the diagnostics summary, and the fixtures and DMX output patch;
- only if you tick them: a show snapshot, and recent chat history;
- `README.txt`, which lists what is in the zip and what was left out, with the reason.

Passwords, tokens, keys, PINs, cookies, private keys and e-mail addresses show as `[redacted]`, and no setting from `.env` is copied in. Names you gave things, and network names and addresses, are kept and can appear in logs and checks. A show snapshot is the show's own files and has to stay loadable, so only the server's own passwords and keys are struck from it, and only as whole words. One that is short (under 8 characters), a number or a single word is left there, since it can't be told from show data: if you typed such a password into a scene or cue name, it goes with the snapshot. If striking one would damage a file, the snapshot is left out and `README.txt` says so. The redaction is automatic, so look through the files before posting them in public.

It is safe to download during a show: it is built off the server's main loop, one at a time, and it runs no check, Wi-Fi scan or DMX test and never talks to QLC+. On a Pi 3 it can take up to a minute.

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
<summary><b><code>http://lights.local:9999</code> refuses to connect</b></summary>

That is expected. QLC+'s page has no login, so its port is
[closed to the network](OPERATIONS.md#qlcs-own-web-page-port-9999):

```bash
./lightsctl.sh open-web        # over SSH
./lightsctl.sh qlc-web status  # is the rule there?
```

To open it to everyone on the network anyway, set `QLC_WEB_LAN=1` in `.env` and
run `./lightsctl.sh qlc-web open`.

If the control server can't reach QLC+ either, that's a different fault: the
rule leaves loopback alone. One exception is a control server on **another**
machine pointed here with `QLC_HOST`; that one needs `qlc-web open`.

</details>

<details>
<summary><b>Tailscale <code>:9443</code> goes to the login page, or shows an error</b></summary>

`:9443` is behind the Lights password. Sign in at
`https://<pi-name>.<tailnet>.ts.net:5443`, then open `:9443` again. A
`500 Internal Server Error` means nginx can't ask the control server: check it
with `./lightsctl.sh control-status`, and update it with `bash scripts/deploy.sh`
if it is old.

</details>

<details>
<summary><b>Reverse proxy /qlc/ path not working</b></summary>

`/qlc/` loads QLC+'s page, but its live connection and Simple Desk link don't
work through it. Use `./lightsctl.sh open-web` instead.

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

Do **not** add networks with `wpa_cli` or by editing `/etc/wpa_supplicant/wpa_supplicant.conf`: NetworkManager ignores that file, and `wpa_cli` changes connect immediately but are gone after a reboot. Use `./lightsctl.sh wifi-add-network` (or `nmcli`) — see [docs/WIFI_RELIABILITY.md](WIFI_RELIABILITY.md).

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
See [docs/CUSTOMIZATION.md](CUSTOMIZATION.md#qlc-version).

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

See [docs/CUSTOMIZATION.md](CUSTOMIZATION.md#qlc-workspace) for full details.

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
