# Licensing: enforcement rules

> **Status: design + prototype.** `control-server/licence.py` implements the
> check as a pure function with tests (`tests/test_licence.py`). Nothing in
> the running app calls it yet. Vendor comparison and the choice of backend:
> [LICENSING_OPTIONS.md](LICENSING_OPTIONS.md).

## The model in one paragraph

A licence is **perpetual for the builds it covers**. It carries an
`updates_until` date; every build released on or before that date runs
forever. Renewing moves the date forward. Seats are **devices**: a machine
that runs the Lights Pi server (a Pi, a Mac, a PC). Phones, tablets and
browsers that connect to it are free and are never counted. A new device gets
a **30-day trial**.

## States

`licence.evaluate(licence_text, public_keys, device_id, build_date, now, last_seen)`
returns one of five states. The app's behaviour for each:

| State | When | DMX output | Editing, scenes, cues, virtual-rig preview |
|---|---|---|---|
| `licensed` | Signed licence for this device, and this build's release date ≤ `updates_until` | On | Yes |
| `trial` | Signed trial file for this device, trial not over (`trial_days_left` ≥ 1) | On | Yes |
| `licensed_updates_expired_for_this_build` | Signed licence for this device, but this build is newer than `updates_until` | **Off** | Yes |
| `unlicensed` | No licence file, or the trial has ended | **Off** | Yes |
| `invalid` | Bad signature, malformed file, wrong product, or a file for another device | **Off** | Yes |

The app never refuses to start and never locks the user out of their show
files. Without a licence it is a full editor with a live preview; only the
output to real fixtures is off.

`licensed_updates_expired_for_this_build` says so plainly: *"Your licence
covers builds released up to 10 Jan 2028. This build is from 1 Mar 2028.
Renew, or reinstall v2.x."* The updater should not offer a build the licence
does not cover without saying so first, so nobody lands in this state by
accident.

## Coverage uses the build date, not the clock

The Pi has no real-time clock and boots with the wrong time until NTP
syncs (or forever, on an offline rig). So:

- A licence's coverage compares two dates baked into files, the build's
  release date and `updates_until`. **The wall clock is never read.** A
  licensed rig with no network and a clock stuck in 1970 runs forever.
- Only the trial reads a clock, and the clock is floored at the latest date
  known to have passed: the build's release date, the trial's issue date and
  `last_seen` (the latest date the app has recorded, persisted by the
  caller). Winding the clock back cannot stretch a trial; a clock that is
  behind just counts from the floor.

## When the check runs

1. **At start-up**, before the first DMX frame. The result decides whether
   output is enabled for this run.
2. **In the background**, on a timer (for example daily) and when a licence
   is entered.

The background check **never stops DMX output that is already running**. A
downgrade found mid-session (a trial that ends during a show, a revoked
licence) shows a banner and takes effect at the next start-up. Upgrades
(a key entered, a trial started) take effect at once.

If the check itself fails (an exception, the licence store unreadable), the
app keeps the last state it recorded and logs the error. A broken licence
check must never be the reason a show goes dark.

## Online refresh and the grace period

Activation and refresh are online, but a licence never depends on staying
online:

- The signed file is the proof. A device that never reaches the server again
  keeps its licence for every covered build.
- When online, the app refreshes in the background (for example weekly). The
  refresh picks up renewals (a new file with a later `updates_until`), seat
  moves and revocations.
- If the server is unreachable, nothing changes.
- If the server says this device's licence has been revoked (refund,
  chargeback, or the seat was released from another device), the app keeps
  working for **at least 30 days**, showing a banner with the date, and
  then deletes the file and falls to `unlicensed`. The 30 days are counted
  with the same floored clock as the trial, so a clock that jumps forward
  cannot cut the grace short.

## Trials

- A trial is a signed file bound to the device ID, issued by the activation
  API. It is one click when the device is online, and the API gives each
  device ID one trial.
- An offline device gets one the same way as an offline licence (below).
- A trial needs no account and no payment details.

## Entering a licence on a headless Pi

The Pi has no screen, so the licence lives in the web UI: **Settings →
Licence**. The page shows:

- the state, the licensee and `updates_until`, or the trial days left;
- this device's ID (`LPD-XXXX-XXXX-XXXX-XXXX`), with a copy button;
- a box to **paste a licence key or licence file**, and a file upload.

Flows:

- **Online Pi:** paste the key and press Activate. The Pi calls the API
  with the key and device ID, and stores the signed file it gets back.
- **Offline Pi:** the page shows the device ID. On any phone or laptop with
  internet, open the customer portal, enter the key and the device ID, and
  download the licence file. Upload it through the same Licence page. The
  armoured text also survives being pasted from an email.

The desktop app shows the same page in its own window.

## Device IDs

`licence.device_id(source, raw)` hashes one hardware-bound value per
platform into `LPD-XXXX-XXXX-XXXX-XXXX`: 80 bits of SHA-256 in base32, so
the raw serial never leaves the machine and the ID can be read out over the
phone.

| Platform | Source | Survives |
|---|---|---|
| Raspberry Pi | SoC serial: `Serial` in `/proc/cpuinfo`, or `/sys/firmware/devicetree/base/serial-number` | Re-flashing the SD card. Moving the card to another Pi is a new device, which is correct. |
| macOS | `IOPlatformUUID` from `ioreg -rd1 -c IOPlatformExpertDevice` | OS reinstall (tied to the logic board) |
| Windows | SMBIOS system UUID (`Win32_ComputerSystemProduct.UUID`), else `MachineGuid` from `HKLM\SOFTWARE\Microsoft\Cryptography` when the board reports a placeholder UUID | Reinstall with SMBIOS; `MachineGuid` changes on reinstall |
| Linux PC | `/sys/class/dmi/id/product_uuid` (root-readable), else `/etc/machine-id` | As Windows |

The parsers reject all-zero serials and placeholder UUIDs (all zeros, all
`F`s, the common OEM filler).

## Seats and moving a licence

- The activation API counts devices per licence and refuses an activation
  past the limit. The licence file can list several device IDs, which is how
  an air-gapped rig with a spare Pi gets one file for both.
- **Releasing a seat:** from the Licence page (online: the API frees the
  seat and the file is deleted) or from the customer portal (the next refresh
  of that device revokes it, with the grace period above). A device that is
  offline for good can be released from the portal. The number of
  self-service moves a year is capped, and support handles the rest.

## Licence file format (v1)

```
-----BEGIN LIGHTS PI LICENCE-----
<base64url(payload JSON)>.<base64url(Ed25519 signature)>
-----END LIGHTS PI LICENCE-----
```

The signature covers `lights-pi-licence:v1:` followed by the payload bytes.
Payload fields: `v`, `product`, `type` (`licence` | `trial`), `licence_id`,
`device_ids`, `issued`, `updates_until` (licence) or `expires` (trial), and
optional `licensee` and `max_devices`. The build embeds the issuer's public
key or keys; `evaluate` accepts a list, so the signing key can be rotated
without stranding old files. The private key lives only in the activation
API.

## What the app sends

Activation, trial and refresh requests carry only the licence key, the
device ID and the app version. There is no telemetry and no show data.

## Not covered yet

- Wiring: where the licence file lives on disk, the start-up gate, the
  background timer, the Settings → Licence page and the updater check.
- Where the output gate sits. Flask is the single writer to QLC+, so the
  gate goes there (no DMX-writing calls, or QLC+'s output patch left
  unassigned) rather than inside QLC+.
- The activation API and customer portal ([LICENSING_OPTIONS.md](LICENSING_OPTIONS.md)).
- `cryptography` is a dev dependency for now. It moves to `requirements.txt`
  when the check is wired in.
