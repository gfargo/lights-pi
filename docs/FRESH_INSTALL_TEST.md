# Fresh-install test: `setup.sh` on a blank SD card

Checks that a brand-new Pi provisions end to end, including lights-pi's QLC+
4.14.4 build (added in v2.24.4). Run it after any change to
`scripts/provisioning/`, `scripts/qlcplus/` or the QLC+ packages. Takes about
30–45 minutes, mostly apt.

**Use a spare SD card.** Keep the studio card out of the Pi (or use a spare Pi)
so the rig is untouched; putting the old card back undoes everything.

## 1. Flash the card

Raspberry Pi Imager:

| Setting  | Value |
|---|---|
| OS | Raspberry Pi OS Lite **32-bit** (Pi 3) — or 64-bit on a Pi 4 or 5 to test arm64 |
| Hostname | `lights-test` (not `lights`, so it can't clash with the studio Pi on mDNS) |
| SSH | On, with your public key |
| Username | `pi` |
| Wi-Fi | The network your workstation is on |

Boot it and wait until this works:

```bash
ssh pi@lights-test.local true && echo reachable
```

## 2. Run setup

From the repo on `main`. Set both Wi-Fi pairs to the same
network if you don't want it to move:

```bash
PI_HOST=lights-test.local PI_USER=pi PI_HOSTNAME=lights-test WIFI1_SSID="..." WIFI1_PSK="..." WIFI2_SSID="..." WIFI2_PSK="..." ./lightsctl.sh setup-full 2>&1 | tee setup-test.log
```

**Pass:** the log starts with `Hardware:` and the right model, and in the
`[5/9] Install QLC+` step it shows

```
  Installing qlcplus 4.14.4-0+lightspi3 (armhf)
  ...
  qlcplus 4.14.4-0+lightspi3 installed and held.
```

and **not** `WARNING: QLC+ from the distro is 4.14.1`. Setup should run through
`[9/9] Done` and on into hardening. If it stops early, keep `setup-test.log`.

Then reboot (Pi 3 optimisations need it):

```bash
PI_HOST=lights-test.local PI_USER=pi ./lightsctl.sh reboot
```

## 3. Check the package and the service

```bash
ssh pi@lights-test.local 'dpkg-query -W qlcplus qlcplus-data; apt-mark showhold; systemctl is-active qlcplus-web; sudo -n -l | grep qlcplus-web'
```

**Pass:**
- both packages at `4.14.4-0+lightspi3`;
- both listed as held;
- `active`;
- the `NOPASSWD: /bin/systemctl restart qlcplus-web.service` line (this is the sudoers step that the `SUDOERS_DROP` fix unblocked).

## 4. The actual bug: more than 30 connections

4.14.1 stops answering after its 30th web connection; 4.14.4 shouldn't.

Run on the Pi: port 9999 is closed to the network.

```bash
ssh pi@lights-test.local "for i in \$(seq 1 60); do curl -s -o /dev/null --max-time 5 -w '%{http_code} ' http://127.0.0.1:9999/; done; echo"
```

**Pass:** 60 × `200`. **Fail:** `000`s starting around request 31.

## 5. Control server and Pi health

```bash
PI_HOST=lights-test.local PI_USER=pi ./lightsctl.sh control-install
```

Open `http://lights-test.local:5000`, go to **Check → Pi health**.

**Pass:** a **QLC+** card showing `4.14.4` and "Connection fix included".

## 6. Re-run the upgrade path

```bash
PI_HOST=lights-test.local PI_USER=pi ./lightsctl.sh update-qlc
```

**Pass:** `qlcplus 4.14.4-0+lightspi3 is already installed ... nothing to do.`,
then QLC+ restarts and comes back.

## Optional

- **Pi 4, 64-bit OS:** repeat steps 1–4; the log should say `(arm64)`.
- **Pi 5, 64-bit OS:** repeat steps 1–5, adding `RTC_CHARGE=1` if the
  rechargeable clock battery is fitted. After the reboot,
  `cat /sys/class/rtc/rtc0/charging_voltage` should print `3000000`. In
  **Check → Run check**, **Power supply** should say `5 A supply detected` on
  the 27 W supply and warn on a 3 A one.
- **DMX:** plug in the ENTTEC and run `./lightsctl.sh test-dmx`.

## Results

Keep `setup-test.log` and the output of steps 3, 4 and 6. Anything that fails
goes in a GitHub issue with them attached.

When you're done, put the studio card back. `control-install` copied your
workstation `.env` (API keys included) onto the test card, so wipe or reflash
it if it's going anywhere else.
