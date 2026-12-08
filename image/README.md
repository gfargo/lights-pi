# SD card image

A flashable image of lights-pi: Raspberry Pi OS (trixie, 64-bit) with QLC+,
the control server and the MCP server already installed, built with
Raspberry Pi's [rpi-image-gen](https://github.com/raspberrypi/rpi-image-gen).
It's for the **Pi 4 and Pi 5**. On a Pi 3, set up Raspberry Pi OS with
`lightsctl.sh setup-full` as the [README](../README.md) describes.

> **New, and not yet booted on hardware.** The image builds; nobody has run a
> show from it. `setup-full` remains the tested way to set up a Pi.

## Use it

1. Download `lights-pi-<version>-arm64.img.xz` from a
   [release](https://github.com/gfargo/lights-pi/releases), and check it
   against the `.sha256` beside it:

   ```bash
   shasum -a 256 -c lights-pi-*-arm64.img.xz.sha256
   ```

2. Write it to a microSD card (8 GB or more) with
   [Raspberry Pi Imager](https://www.raspberrypi.com/software/): **Use
   custom**. Imager's customisation screen doesn't apply to custom images; use
   the next step instead.
3. Before the card goes into the Pi, edit two files on its `BOOT` volume:
   - `user-data`: add your SSH key, or a password of your own. The image has
     **no default password**; without this you can't log in over SSH.
   - `network-config`: your Wi-Fi. Skip it if you use Ethernet.
4. Plug in the DMX interface and power. The first boot takes a minute or two
   while the card is filled out. Then open <http://lights.local:5000>.

The image starts with an empty workspace patched to the DMX USB interface.
Add your fixtures, or deploy a workspace with `lightsctl.sh deploy`.

## What's on it

The same things the provisioning scripts set up: QLC+ (lights-pi's fixed
build, held), `qlcplus-web`, `lighting-control` (:5000), `lighting-mcp`
(:5001), the Wi-Fi watchdog, ufw, unattended security upgrades, the hardware
watchdog and the ENTTEC udev rule. The account is `pi`, so use
`PI_USER=pi` with `lightsctl.sh` and `deploy.sh`.

There's no web password out of the box: anyone on the network can drive the
lights, as after a manual install. Set `LIGHTS_PASSWORD` in
`~/control-server/.env` to require one. To turn the MCP server off:
`sudo systemctl disable --now lighting-mcp`.

Not included: nginx's landing page and HTTPS (`lightsctl.sh landing-setup`,
`setup-ssl`), nightly backups, and Tailscale.

Every release also carries an SBOM (`.sbom.spdx.json`, SPDX) listing the
packages in the image, the Python ones included.

## Build it

The [SD card image](../.github/workflows/image.yml) workflow builds one for
every `v*` release and attaches it, builds weekly to catch upstream changes,
and can be run by hand. To build locally, from a committed tree:

```bash
image/build.sh --docker   # Apple silicon Mac, or any arm64 machine with Docker
```

```bash
image/build.sh            # Debian trixie arm64: a Pi 4 or 5, or a VM
```

Results land in `image/out/`. Building needs about 15 GB of free disk and a
network connection. `--docker` runs a privileged container: rpi-image-gen
mounts filesystems while it builds.

## Add to it

`config/lights-pi.yaml` picks the device, the disk layout and one layer,
`layer/lights-pi.yaml`, which does the work (packages in the YAML, the rest in
`layer/lights-pi.d/`). To build a variant, make a directory with its own
`config/` and `layer/`, include the base config, and lay it over this one:

```yaml
# my-variant/config/my-variant.yaml
include:
  file: lights-pi.yaml
layer:
  extra: my-layer          # my-variant/layer/my-layer.yaml
```

```bash
image/build.sh --extra my-variant --config my-variant
```

The unit files in the layer copy the ones the provisioning scripts write;
`control-server/tests/test_image.py` fails when they drift.
