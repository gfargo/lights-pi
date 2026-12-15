# Tailscale — Remote Access to Your Lighting Pi

Access your lighting rig from anywhere using [Tailscale](https://tailscale.com),
a zero-config mesh VPN. Once set up, you can reach the Pi from any device on
your tailnet — no port forwarding, no dynamic DNS, no firewall holes.

---

## Why Tailscale?

- **Access from anywhere** — Control lights from your phone at home, a laptop
  at a café, or a tablet backstage at a different venue.
- **Zero network configuration** — No router port-forwarding or static IPs
  needed. Works through NATs and firewalls automatically.
- **Encrypted by default** — All traffic between devices is WireGuard-encrypted.
- **Free tier** — Tailscale's personal plan supports up to 100 devices.

---

## Installation

### Prerequisites

- A [Tailscale account](https://login.tailscale.com/start) (free)
- SSH access to your Pi (`./lightsctl.sh ssh`)
- Tailscale installed on at least one other device (phone, laptop, etc.)

### Install on the Pi

SSH into the Pi and run the official install script:

```bash
./lightsctl.sh ssh
# Then on the Pi:
curl -fsSL https://tailscale.com/install.sh | sh
```

This adds the Tailscale apt repo and installs the package. On Raspbian, it
automatically detects the correct architecture (armhf/arm64).

### Enable and Authenticate

```bash
# On the Pi:
sudo systemctl enable --now tailscaled
sudo tailscale up
```

This prints an authentication URL. Open it in your browser, log in to your
Tailscale account, and authorize the device. The Pi joins your tailnet
immediately.

### Verify

```bash
# On the Pi:
tailscale status
```

You should see your Pi listed with a `100.x.x.x` IP, along with your other
devices.

---

## Accessing Services Over Tailscale

Once the Pi is on your tailnet, all services are reachable via the Tailscale IP
or MagicDNS hostname:

| Service | Local URL | Tailscale URL |
|---------|-----------|---------------|
| Landing page | `http://lights.local` | `http://lights.<tailnet>.ts.net` |
| QLC+ Web UI | `./lightsctl.sh open-web` | `https://lights.<tailnet>.ts.net:9443` ([below](#trusted-https-over-tailscale)) |
| Control Server | `http://lights.local:5000` | `http://lights.<tailnet>.ts.net:5000` |
| MCP Server | `http://lights.local:5001` | `http://lights.<tailnet>.ts.net:5001` |

> **MagicDNS**: Tailscale automatically provides a DNS name based on the Pi's
> hostname. If your Pi is named `lights`, the MagicDNS name will be
> `lights.<your-tailnet>.ts.net`.

---

## Trusted HTTPS over Tailscale

```bash
./lightsctl.sh tailscale-https install   # or: status | remove
```

This uses `tailscale serve` and a Tailscale certificate for the Pi's
`ts.net` name:

| URL | Service |
|---|---|
| `https://<pi-name>.<tailnet>.ts.net` | Landing page (nginx, `:443`) |
| `https://<pi-name>.<tailnet>.ts.net:5443` | Control server |
| `https://<pi-name>.<tailnet>.ts.net:9443` | QLC+ web UI, behind the Lights password |

QLC+'s own page has no login, so `:9443` asks the control server first. With
`LIGHTS_PASSWORD` set, sign in at `:5443`, then open `:9443`; without one,
anyone on your tailnet can open it (the installer says so). Set one with
`./lightsctl.sh set-password`; no reinstall is needed. `:9443` needs the control
server running.

**Installed before this?** Run `./lightsctl.sh tailscale-https install` again;
`status` says whether `:9443` has the login.

The plain `:5000` port keeps working, and `https://lights.local`
keeps its mkcert certificate. Port 9999 is
[closed to the network](OPERATIONS.md#qlcs-own-web-page-port-9999), the tailnet
included. A weekly systemd timer renews the certificate.
HTTPS is what lets phones install the PWA and
use the microphone when you are off the LAN. MagicDNS and HTTPS certificates
must be enabled for the tailnet in the Tailscale admin console.

## Firewall Considerations

Tailscale traffic uses the `tailscale0` virtual interface and bypasses `ufw`
rules by default, so what `ufw` closes on the local network stays reachable over
your tailnet. The one exception is QLC+'s port 9999:
[its own rule](OPERATIONS.md#qlcs-own-web-page-port-9999) holds on the tailnet
too.

If you want to restrict which tailnet devices can access specific ports, use
[Tailscale ACLs](https://tailscale.com/kb/1018/acls) in your admin console.

---

## Optional: SSH Over Tailscale

You can also SSH to the Pi from anywhere on your tailnet:

```bash
ssh <pi-user>@100.x.x.x
# or with MagicDNS:
ssh <pi-user>@lights.<tailnet>.ts.net
```

This is useful when your Pi isn't on the same local network (e.g., it's at the
studio and you're at home).

---

## Optional: Tailscale Funnel (Public Access)

If you need to share access with someone NOT on your tailnet (e.g., a guest
lighting operator), you can temporarily expose a port publicly:

```bash
# On the Pi:
sudo tailscale funnel 5000
```

This gives a public HTTPS URL anyone can use. Remove it when done:

```bash
sudo tailscale funnel --remove 5000
```

> ⚠️ **Security**: Funnel exposes your service to the internet. Only use it
> temporarily and for non-sensitive services. Set `LIGHTS_PASSWORD` in `.env`
> before funneling — without it the control server is wide open to anyone
> with the URL. See [OPERATIONS.md, Authentication](OPERATIONS.md#authentication).

---

## Troubleshooting

### Pi not appearing in tailnet

```bash
# Check daemon status
sudo systemctl status tailscaled

# Re-authenticate if needed
sudo tailscale up --reset
```

### MagicDNS not resolving

Ensure MagicDNS is enabled in your [Tailscale admin console](https://login.tailscale.com/admin/dns).
The Pi's hostname in Tailscale matches whatever `hostname` returns on the Pi.

### High latency

Tailscale uses direct connections when possible (DERP relay as fallback).
Check if the connection is direct:

```bash
tailscale status
# Look for "direct" vs "relay" in the connection type
tailscale ping lights
```

If using a relay, ensure both devices allow UDP traffic on port 41641.

---

## Uninstalling

```bash
# On the Pi:
sudo tailscale down
sudo apt remove tailscale
sudo rm /etc/apt/sources.list.d/tailscale.list
```
