"""Licence check: verify a signed licence file and decide what this build may do.

Prototype, not wired into the app yet. See docs/LICENSING.md for the rules
the app applies on top of the state returned here.

A licence file is an Ed25519-signed JSON payload, armoured so it survives
being pasted into a text box or an email::

    -----BEGIN LIGHTS PI LICENCE-----
    <base64url(payload JSON)>.<base64url(signature)>   (wrapped, whitespace ignored)
    -----END LIGHTS PI LICENCE-----

The signature covers ``SIGNING_PREFIX + payload bytes``. Payload fields (v1):

    v              1
    product        "lights-pi"
    type           "licence" or "trial"
    licence_id     opaque id from the activation API
    device_ids     list of device ids (see device_id()) the file is good for
    issued         "YYYY-MM-DD"
    updates_until  "YYYY-MM-DD"  (licence) last release date the licence covers
    expires        "YYYY-MM-DD"  (trial) first day the trial no longer runs
    licensee       optional display name
    max_devices    optional, informational (the API enforces the seat count)

Coverage is decided by the build's release date, never the wall clock: a
licence covers every build released on or before ``updates_until``, forever.
The Pi has no RTC and boots with the wrong time, so only the trial looks at a
clock, and even then the clock is floored at the latest date we know has
passed (the build date, the issue date, and any later date the caller has
seen), so setting the clock back cannot stretch a trial.

Pure helpers only (no I/O) so they can be unit tested. Ed25519 comes from
the ``cryptography`` package, imported when a signature is checked.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime

LICENSED = "licensed"
UPDATES_EXPIRED = "licensed_updates_expired_for_this_build"
TRIAL = "trial"
UNLICENSED = "unlicensed"
INVALID = "invalid"

STATES = (LICENSED, UPDATES_EXPIRED, TRIAL, UNLICENSED, INVALID)

PRODUCT = "lights-pi"
FORMAT_VERSION = 1
SIGNING_PREFIX = b"lights-pi-licence:v1:"
ARMOUR_BEGIN = "-----BEGIN LIGHTS PI LICENCE-----"
ARMOUR_END = "-----END LIGHTS PI LICENCE-----"
MAX_LICENCE_CHARS = 16_384
MAX_DEVICE_IDS = 256


@dataclass(frozen=True)
class LicenceStatus:
    state: str
    reason: str = ""
    licence_id: str | None = None
    licensee: str | None = None
    updates_until: date | None = None
    trial_days_left: int | None = None
    max_devices: int | None = None

    @property
    def dmx_output(self) -> bool:
        """Whether this build may send DMX. Editing and the preview always work."""
        return self.state in (LICENSED, TRIAL)

    def to_dict(self) -> dict:
        return {
            "state": self.state,
            "reason": self.reason,
            "licence_id": self.licence_id,
            "licensee": self.licensee,
            "updates_until": self.updates_until.isoformat() if self.updates_until else None,
            "trial_days_left": self.trial_days_left,
            "max_devices": self.max_devices,
            "dmx_output": self.dmx_output,
        }


class LicenceError(ValueError):
    """The text is not a well-formed, correctly signed licence."""


# ── encoding ──────────────────────────────────────────────────────────


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]*", text):
        raise LicenceError("licence text is not base64url")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as exc:
        raise LicenceError("licence text is not base64url") from exc


def encode_licence(payload: dict, sign) -> str:
    """Armoured licence text for ``payload``. ``sign(message: bytes) -> bytes``
    is the issuer's Ed25519 signer (the private key never ships in the app)."""
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sig = sign(SIGNING_PREFIX + body)
    blob = f"{_b64url_encode(body)}.{_b64url_encode(sig)}"
    lines = [blob[i:i + 64] for i in range(0, len(blob), 64)]
    return "\n".join([ARMOUR_BEGIN, *lines, ARMOUR_END]) + "\n"


def split_licence(text: str) -> tuple[bytes, bytes]:
    """(payload bytes, signature) from armoured or bare licence text."""
    if not isinstance(text, str):
        raise LicenceError("licence must be text")
    if len(text) > MAX_LICENCE_CHARS:
        raise LicenceError("licence text is too long")
    body = text.strip()
    if ARMOUR_BEGIN in body or ARMOUR_END in body:
        start, end = body.find(ARMOUR_BEGIN), body.find(ARMOUR_END)
        if start < 0 or end < start:
            raise LicenceError("licence armour is broken")
        body = body[start + len(ARMOUR_BEGIN):end]
    body = "".join(body.split())
    if body.count(".") != 1:
        raise LicenceError("licence text is not payload.signature")
    payload_b64, sig_b64 = body.split(".")
    payload, sig = _b64url_decode(payload_b64), _b64url_decode(sig_b64)
    if not payload or len(sig) != 64:
        raise LicenceError("licence signature is the wrong size")
    return payload, sig


# ── signature ─────────────────────────────────────────────────────────


def public_key_from_hex(text: str) -> bytes:
    """32-byte Ed25519 public key from the hex string baked into a build."""
    raw = bytes.fromhex(text.strip())
    if len(raw) != 32:
        raise ValueError("an Ed25519 public key is 32 bytes")
    return raw


def _ed25519_verify(public_key: bytes, signature: bytes, message: bytes) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, message)
    except (InvalidSignature, ValueError):
        return False
    return True


def verify_signature(payload: bytes, signature: bytes, public_keys) -> bool:
    """True if any of ``public_keys`` (one key or several, for key rotation)
    signed ``payload``."""
    keys = [public_keys] if isinstance(public_keys, (bytes, bytearray)) else list(public_keys)
    message = SIGNING_PREFIX + payload
    return any(len(k) == 32 and _ed25519_verify(bytes(k), signature, message) for k in keys)


# ── payload ───────────────────────────────────────────────────────────


def _parse_date(value, field: str) -> date:
    if not isinstance(value, str):
        raise LicenceError(f"{field} must be a YYYY-MM-DD date")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise LicenceError(f"{field} must be a YYYY-MM-DD date") from exc


def parse_payload(payload: bytes) -> dict:
    """Validated payload with dates as ``date``. Raises LicenceError."""
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise LicenceError("licence payload is not JSON") from exc
    if not isinstance(data, dict):
        raise LicenceError("licence payload is not an object")
    if data.get("v") != FORMAT_VERSION:
        raise LicenceError("licence format version is not supported")
    if data.get("product") != PRODUCT:
        raise LicenceError("licence is for another product")
    kind = data.get("type")
    if kind not in ("licence", "trial"):
        raise LicenceError("licence type is unknown")
    licence_id = data.get("licence_id")
    if not isinstance(licence_id, str) or not licence_id:
        raise LicenceError("licence id is missing")
    devices = data.get("device_ids")
    if (not isinstance(devices, list) or not devices or len(devices) > MAX_DEVICE_IDS
            or not all(isinstance(d, str) and d for d in devices)):
        raise LicenceError("licence device list is missing or malformed")
    out = {
        "type": kind,
        "licence_id": licence_id,
        "device_ids": [normalize_device_id(d) for d in devices],
        "issued": _parse_date(data.get("issued"), "issued"),
        "licensee": data.get("licensee") if isinstance(data.get("licensee"), str) else None,
        "max_devices": None,
        "updates_until": None,
        "expires": None,
    }
    max_devices = data.get("max_devices")
    if isinstance(max_devices, int) and not isinstance(max_devices, bool) and max_devices > 0:
        out["max_devices"] = max_devices
    if kind == "licence":
        out["updates_until"] = _parse_date(data.get("updates_until"), "updates_until")
    else:
        out["expires"] = _parse_date(data.get("expires"), "expires")
        if out["expires"] <= out["issued"]:
            raise LicenceError("trial ends before it starts")
    return out


# ── clock ─────────────────────────────────────────────────────────────


def _as_date(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(UTC)
        return value.date()
    if isinstance(value, date):
        return value
    raise TypeError("expected a date or datetime")


def effective_today(now=None, *floors) -> date | None:
    """The date to judge a trial by: the clock, but never earlier than any
    date we know has already passed (build date, issue date, last seen).
    A Pi that boots in 1970 or a clock wound back cannot extend a trial."""
    known = [d for d in (_as_date(v) for v in (now, *floors)) if d is not None]
    return max(known) if known else None


# ── the check ─────────────────────────────────────────────────────────


def evaluate(licence_text, public_keys, device_id: str, build_date,
             now=None, last_seen=None) -> LicenceStatus:
    """Licence state for this device and this build.

    licence_text  the stored licence file, or None / "" if there is none
    public_keys   the issuer's Ed25519 public key (32 bytes) or a list of them
    device_id     this machine's id (see device_id())
    build_date    the release date of the running build (``date``)
    now           wall clock; only a trial reads it
    last_seen     latest date the app has recorded seeing (caller persists it),
                  so a clock set back cannot rewind a trial
    """
    build = _as_date(build_date)
    if build is None:
        raise TypeError("build_date is required")
    if licence_text is None or (isinstance(licence_text, str) and not licence_text.strip()):
        return LicenceStatus(UNLICENSED, "no licence installed")
    try:
        payload, sig = split_licence(licence_text)
        if not verify_signature(payload, sig, public_keys):
            return LicenceStatus(INVALID, "signature does not match")
        lic = parse_payload(payload)
    except LicenceError as exc:
        return LicenceStatus(INVALID, str(exc))

    common = {
        "licence_id": lic["licence_id"],
        "licensee": lic["licensee"],
        "max_devices": lic["max_devices"],
        "updates_until": lic["updates_until"],
    }
    if normalize_device_id(device_id) not in lic["device_ids"]:
        return LicenceStatus(INVALID, "licence is for another device", **common)

    if lic["type"] == "licence":
        if build <= lic["updates_until"]:
            return LicenceStatus(LICENSED, "", **common)
        return LicenceStatus(
            UPDATES_EXPIRED,
            f"updates ended {lic['updates_until'].isoformat()}; "
            f"this build is from {build.isoformat()}",
            **common,
        )

    today = effective_today(now, build, lic["issued"], last_seen)
    days_left = (lic["expires"] - today).days
    if days_left <= 0:
        return LicenceStatus(UNLICENSED, "trial ended", **common)
    return LicenceStatus(TRIAL, "", trial_days_left=days_left, **common)


# ── device id ─────────────────────────────────────────────────────────
#
# Each platform has one hardware-bound source the app reads (the I/O lives
# in the caller); the helpers below parse what it read and hash it, so the
# raw serial never leaves the machine.
#
#   Raspberry Pi  SoC serial: "Serial" in /proc/cpuinfo (or
#                 /sys/firmware/devicetree/base/serial-number). Burned into
#                 the chip, survives re-flashing the SD card; moving the card
#                 to another Pi is a new device, which is correct.
#   macOS         IOPlatformUUID from `ioreg -rd1 -c IOPlatformExpertDevice`.
#                 Tied to the logic board, survives an OS reinstall.
#   Windows       SMBIOS system UUID (Win32_ComputerSystemProduct.UUID),
#                 which survives a reinstall; fall back to MachineGuid
#                 (HKLM\SOFTWARE\Microsoft\Cryptography) when the board
#                 reports a placeholder UUID. MachineGuid changes on reinstall.
#   Linux PC      /sys/class/dmi/id/product_uuid (root-readable) with the same
#                 placeholder check, else /etc/machine-id.

DEVICE_SOURCES = ("pi-serial", "mac-platform-uuid", "smbios-uuid", "windows-machine-guid",
                  "linux-machine-id")
DEVICE_ID_PREFIX = "LPD"

_UUID_RE = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")
_PLACEHOLDER_UUIDS = {
    "00000000-0000-0000-0000-000000000000",
    "ffffffff-ffff-ffff-ffff-ffffffffffff",
    "03000200-0400-0500-0006-000700080009",  # common OEM "To be filled by O.E.M." value
}


def pi_serial_from_cpuinfo(text: str) -> str | None:
    """The SoC serial from /proc/cpuinfo, lower-case hex, or None."""
    m = re.search(r"^Serial\s*:\s*([0-9A-Fa-f]{8,16})\s*$", text or "", re.MULTILINE)
    if not m or not m.group(1).strip("0"):
        return None
    return m.group(1).lower()


def pi_serial_from_devicetree(raw: bytes | str) -> str | None:
    """The serial from /sys/firmware/devicetree/base/serial-number (NUL-terminated)."""
    if isinstance(raw, bytes):
        raw = raw.decode("ascii", "ignore")
    serial = (raw or "").strip("\x00").strip()
    if not re.fullmatch(r"[0-9A-Fa-f]{8,16}", serial) or not serial.strip("0"):
        return None
    return serial.lower()


def mac_platform_uuid_from_ioreg(text: str) -> str | None:
    m = re.search(r'"IOPlatformUUID"\s*=\s*"(' + _UUID_RE.pattern + r')"', text or "")
    return usable_uuid(m.group(1)) if m else None


def windows_machine_guid_from_reg(text: str) -> str | None:
    """MachineGuid from `reg query HKLM\\SOFTWARE\\Microsoft\\Cryptography /v MachineGuid`."""
    m = re.search(r"MachineGuid\s+REG_SZ\s+(" + _UUID_RE.pattern + r")", text or "")
    return usable_uuid(m.group(1)) if m else None


def usable_uuid(text: str) -> str | None:
    """Lower-case UUID, or None for blanks and well-known placeholder values."""
    value = (text or "").strip().lower()
    if not _UUID_RE.fullmatch(value) or value in _PLACEHOLDER_UUIDS:
        return None
    return value


def linux_machine_id(text: str) -> str | None:
    value = (text or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{32}", value) or not value.strip("0"):
        return None
    return value


def device_id(source: str, raw: str) -> str:
    """Stable, non-reversible device id like ``LPD-ABCD-EFGH-IJKL-MNOP``.

    80 bits of SHA-256 over the source kind and its value, in base32 so it
    can be read out over the phone. Raises ValueError on an unknown source
    or an empty value."""
    if source not in DEVICE_SOURCES:
        raise ValueError(f"unknown device id source {source!r}")
    value = (raw or "").strip().lower()
    if not value:
        raise ValueError("device id source value is empty")
    digest = hashlib.sha256(f"lights-pi/device/v1/{source}:{value}".encode()).digest()
    code = base64.b32encode(digest[:10]).decode("ascii")
    return "-".join([DEVICE_ID_PREFIX, *(code[i:i + 4] for i in range(0, 16, 4))])


def normalize_device_id(text: str) -> str:
    """Upper-case, hyphenated form, so ids typed by hand still match."""
    compact = re.sub(r"[^0-9A-Za-z]", "", text or "").upper()
    if compact.startswith(DEVICE_ID_PREFIX) and len(compact) == len(DEVICE_ID_PREFIX) + 16:
        body = compact[len(DEVICE_ID_PREFIX):]
        return "-".join([DEVICE_ID_PREFIX, *(body[i:i + 4] for i in range(0, 16, 4))])
    return compact
