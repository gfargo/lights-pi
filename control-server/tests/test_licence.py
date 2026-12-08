"""licence.py: signed licence files, build-date coverage, trials, device ids."""
from datetime import UTC, date, datetime, timedelta, timezone

import licence as lic
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

DEVICE = lic.device_id("pi-serial", "00000000a1b2c3d4")
OTHER_DEVICE = lic.device_id("pi-serial", "00000000deadbeef")
BUILD = date(2027, 3, 1)


def _keypair():
    key = Ed25519PrivateKey.generate()
    return key, key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


ISSUER, PUBLIC = _keypair()


def _licence(**overrides):
    payload = {
        "v": 1,
        "product": "lights-pi",
        "type": "licence",
        "licence_id": "lic_123",
        "device_ids": [DEVICE],
        "issued": "2027-01-10",
        "updates_until": "2028-01-10",
        "licensee": "Riversway Studio",
        "max_devices": 2,
    }
    payload.update(overrides)
    return {k: v for k, v in payload.items() if v is not None}


def _trial(**overrides):
    payload = _licence(type="trial", updates_until=None, licensee=None, max_devices=None,
                       licence_id="trial_9", issued="2027-03-05", expires="2027-04-04")
    payload.update(overrides)
    return payload


def _signed(payload, key=ISSUER):
    return lic.encode_licence(payload, key.sign)


def _eval(text, **kw):
    kw.setdefault("public_keys", PUBLIC)
    kw.setdefault("device_id", DEVICE)
    kw.setdefault("build_date", BUILD)
    return lic.evaluate(text, **kw)


# ── licensed / updates expired: decided by build date only ────────────


def test_licence_covers_builds_up_to_updates_until():
    status = _eval(_signed(_licence()))
    assert status.state == lic.LICENSED
    assert status.dmx_output
    assert status.licence_id == "lic_123"
    assert status.licensee == "Riversway Studio"
    assert status.updates_until == date(2028, 1, 10)
    assert status.max_devices == 2
    assert status.trial_days_left is None


def test_build_released_on_last_update_day_is_covered():
    assert _eval(_signed(_licence()), build_date=date(2028, 1, 10)).state == lic.LICENSED


def test_newer_build_after_updates_end():
    status = _eval(_signed(_licence()), build_date=date(2028, 1, 11))
    assert status.state == lic.UPDATES_EXPIRED
    assert not status.dmx_output
    assert "2028-01-10" in status.reason and "2028-01-11" in status.reason


@pytest.mark.parametrize("now", [None, datetime(1970, 1, 1, tzinfo=UTC),
                                 datetime(2099, 1, 1), date(2030, 6, 1)])
def test_licence_ignores_the_wall_clock(now):
    """The Pi has no RTC: a licence never expires by clock, only by build date."""
    assert _eval(_signed(_licence()), now=now).state == lic.LICENSED
    assert _eval(_signed(_licence()), now=now,
                 build_date=date(2028, 2, 1)).state == lic.UPDATES_EXPIRED


def test_build_date_accepts_datetime():
    assert _eval(_signed(_licence()), build_date=datetime(2027, 3, 1, 12, 0)).state == lic.LICENSED


def test_build_date_is_required():
    with pytest.raises(TypeError):
        _eval(_signed(_licence()), build_date=None)


# ── trial: the only thing that reads a clock ──────────────────────────


def test_trial_days_left():
    status = _eval(_signed(_trial()), now=datetime(2027, 3, 20, 9, 0, tzinfo=UTC))
    assert status.state == lic.TRIAL
    assert status.trial_days_left == 15
    assert status.dmx_output


def test_trial_last_day_and_end():
    text = _signed(_trial())
    assert _eval(text, now=date(2027, 4, 3)).trial_days_left == 1
    ended = _eval(text, now=date(2027, 4, 4))
    assert ended.state == lic.UNLICENSED and ended.reason == "trial ended"
    assert not ended.dmx_output


def test_trial_clock_before_issue_cannot_add_days():
    """A Pi booting in 1970 counts from the issue date, never before it."""
    text = _signed(_trial())
    assert _eval(text, now=datetime(1970, 1, 1)).trial_days_left == 30
    assert _eval(text, now=None).trial_days_left == 30


def test_trial_clock_floored_by_build_date():
    status = _eval(_signed(_trial()), now=date(2027, 3, 6), build_date=date(2027, 3, 25))
    assert status.trial_days_left == 10


def test_trial_clock_floored_by_last_seen():
    """Winding the clock back after the app has seen a later date does nothing."""
    text = _signed(_trial())
    status = _eval(text, now=date(2027, 3, 6), last_seen=date(2027, 4, 1))
    assert status.trial_days_left == 3
    assert _eval(text, now=date(2027, 3, 6), last_seen=date(2027, 4, 10)).state == lic.UNLICENSED


def test_trial_aware_datetime_judged_in_utc():
    late_evening_west = datetime(2027, 4, 3, 22, 0, tzinfo=timezone(timedelta(hours=-5)))
    assert _eval(_signed(_trial()), now=late_evening_west).state == lic.UNLICENSED


def test_trial_must_end_after_it_starts():
    status = _eval(_signed(_trial(expires="2027-03-05")))
    assert status.state == lic.INVALID


# ── unlicensed / invalid ──────────────────────────────────────────────


@pytest.mark.parametrize("text", [None, "", "   \n"])
def test_no_licence_is_unlicensed(text):
    status = _eval(text)
    assert status.state == lic.UNLICENSED and not status.dmx_output


def test_other_device_is_invalid():
    status = _eval(_signed(_licence()), device_id=OTHER_DEVICE)
    assert status.state == lic.INVALID
    assert "another device" in status.reason
    assert status.licence_id == "lic_123"  # still shown, so support can find it


def test_multi_device_file_for_air_gapped_rigs():
    text = _signed(_licence(device_ids=[OTHER_DEVICE, DEVICE]))
    assert _eval(text).state == lic.LICENSED
    assert _eval(text, device_id=OTHER_DEVICE).state == lic.LICENSED


def test_hand_typed_device_id_still_matches():
    sloppy = DEVICE.lower().replace("-", " ")
    assert _eval(_signed(_licence(device_ids=[sloppy]))).state == lic.LICENSED
    assert _eval(_signed(_licence()), device_id=sloppy).state == lic.LICENSED


def test_wrong_key_is_invalid():
    other, _ = _keypair()
    status = _eval(_signed(_licence(), key=other))
    assert status.state == lic.INVALID and "signature" in status.reason


def test_key_rotation_accepts_any_listed_key():
    other, other_public = _keypair()
    text = _signed(_licence(), key=other)
    assert _eval(text, public_keys=[PUBLIC, other_public]).state == lic.LICENSED
    assert _eval(text, public_keys=[PUBLIC]).state == lic.INVALID
    assert _eval(text, public_keys=[b"short", PUBLIC]).state == lic.INVALID


def test_tampered_payload_is_invalid():
    text = _signed(_licence())
    payload, sig = lic.split_licence(text)
    forged = payload.replace(b"2028-01-10", b"2099-01-10")
    blob = f"{lic._b64url_encode(forged)}.{lic._b64url_encode(sig)}"
    assert _eval(blob).state == lic.INVALID


@pytest.mark.parametrize("text", [
    "not a licence",
    "a.b.c",
    "####.####",
    lic.ARMOUR_BEGIN + "\nabc.def\n",
    lic.ARMOUR_END + "\nabc.def\n" + lic.ARMOUR_BEGIN,
    "x" * (lic.MAX_LICENCE_CHARS + 1),
    "eyJ2IjoxfQ.AAAA",  # signature too short
])
def test_malformed_text_is_invalid(text):
    assert _eval(text).state == lic.INVALID


def test_non_text_is_invalid():
    assert _eval(b"bytes").state == lic.INVALID


@pytest.mark.parametrize("overrides,reason", [
    ({"v": 2}, "version"),
    ({"product": "other"}, "product"),
    ({"type": "lifetime"}, "type"),
    ({"licence_id": ""}, "id"),
    ({"device_ids": []}, "device"),
    ({"device_ids": "LPD-AAAA"}, "device"),
    ({"device_ids": [DEVICE, 7]}, "device"),
    ({"issued": "next tuesday"}, "issued"),
    ({"updates_until": None}, "updates_until"),
    ({"updates_until": 20280110}, "updates_until"),
])
def test_signed_but_malformed_payload_is_invalid(overrides, reason):
    status = _eval(_signed(_licence(**overrides)))
    assert status.state == lic.INVALID
    assert reason in status.reason


def test_signed_non_object_payload_is_invalid():
    body = b"[1,2]"
    blob = f"{lic._b64url_encode(body)}.{lic._b64url_encode(ISSUER.sign(lic.SIGNING_PREFIX + body))}"
    assert _eval(blob).state == lic.INVALID


def test_trial_without_expiry_is_invalid():
    assert _eval(_signed(_trial(expires=None))).state == lic.INVALID


def test_optional_fields_are_ignored_when_malformed():
    status = _eval(_signed(_licence(max_devices=True, licensee=["x"])))
    assert status.state == lic.LICENSED
    assert status.max_devices is None and status.licensee is None


# ── format ────────────────────────────────────────────────────────────


def test_armour_and_wrapping_survive_paste():
    text = _signed(_licence())
    assert text.startswith(lic.ARMOUR_BEGIN) and text.rstrip().endswith(lic.ARMOUR_END)
    assert all(len(line) <= 64 for line in text.splitlines()[1:-1])
    pasted = "Here is your key:\r\n\r\n  " + text.replace("\n", "\r\n    ") + "\r\nThanks!"
    assert _eval(pasted).state == lic.LICENSED


def test_bare_blob_without_armour():
    body = "".join(_signed(_licence()).splitlines()[1:-1])
    assert _eval(body).state == lic.LICENSED


def test_status_to_dict():
    d = _eval(_signed(_trial()), now=date(2027, 3, 10)).to_dict()
    assert d["state"] == "trial" and d["trial_days_left"] == 25 and d["dmx_output"] is True
    assert d["updates_until"] is None
    d = _eval(_signed(_licence())).to_dict()
    assert d["updates_until"] == "2028-01-10"
    assert set(d) == {"state", "reason", "licence_id", "licensee", "updates_until",
                      "trial_days_left", "max_devices", "dmx_output"}


def test_public_key_from_hex():
    assert lic.public_key_from_hex(PUBLIC.hex()) == PUBLIC
    with pytest.raises(ValueError):
        lic.public_key_from_hex("abcd")


def test_states_are_the_documented_five():
    assert lic.STATES == ("licensed", "licensed_updates_expired_for_this_build", "trial",
                          "unlicensed", "invalid")


# ── device ids ────────────────────────────────────────────────────────


CPUINFO = """processor\t: 3
model name\t: ARMv7 Processor rev 4 (v7l)
Hardware\t: BCM2835
Revision\t: a02082
Serial\t\t: 00000000A1B2C3D4
Model\t\t: Raspberry Pi 3 Model B Rev 1.2
"""


def test_pi_serial_from_cpuinfo():
    assert lic.pi_serial_from_cpuinfo(CPUINFO) == "00000000a1b2c3d4"
    assert lic.pi_serial_from_cpuinfo("Serial\t\t: 0000000000000000\n") is None
    assert lic.pi_serial_from_cpuinfo("processor : 0\n") is None
    assert lic.pi_serial_from_cpuinfo(None) is None


def test_pi_serial_from_devicetree():
    assert lic.pi_serial_from_devicetree(b"00000000a1b2c3d4\x00") == "00000000a1b2c3d4"
    assert lic.pi_serial_from_devicetree(b"\x00") is None
    assert lic.pi_serial_from_devicetree("zz") is None


def test_mac_platform_uuid_from_ioreg():
    out = ('+-o J314sAP  <class IOPlatformExpertDevice>\n'
           '    "IOPlatformSerialNumber" = "C02XXXXXXX"\n'
           '    "IOPlatformUUID" = "1A2B3C4D-1111-2222-3333-444455556666"\n')
    assert lic.mac_platform_uuid_from_ioreg(out) == "1a2b3c4d-1111-2222-3333-444455556666"
    assert lic.mac_platform_uuid_from_ioreg('"IOPlatformSerialNumber" = "x"') is None


def test_windows_machine_guid_from_reg():
    out = ("\r\nHKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Cryptography\r\n"
           "    MachineGuid    REG_SZ    6f1c2e1a-0000-4b7d-9a2e-1234567890ab\r\n")
    assert lic.windows_machine_guid_from_reg(out) == "6f1c2e1a-0000-4b7d-9a2e-1234567890ab"
    assert lic.windows_machine_guid_from_reg("ERROR: not found") is None


@pytest.mark.parametrize("value", ["00000000-0000-0000-0000-000000000000",
                                   "FFFFFFFF-FFFF-FFFF-FFFF-FFFFFFFFFFFF",
                                   "03000200-0400-0500-0006-000700080009", "", "not-a-uuid"])
def test_placeholder_smbios_uuids_are_rejected(value):
    assert lic.usable_uuid(value) is None


def test_linux_machine_id():
    assert lic.linux_machine_id("0123456789abcdef0123456789abcdef\n") == "0123456789abcdef0123456789abcdef"
    assert lic.linux_machine_id("0" * 32) is None
    assert lic.linux_machine_id("short") is None


def test_device_id_is_stable_and_readable():
    a = lic.device_id("pi-serial", "00000000a1b2c3d4")
    assert a == lic.device_id("pi-serial", " 00000000A1B2C3D4\n")
    assert a.startswith("LPD-") and len(a.split("-")) == 5
    assert all(len(group) == 4 for group in a.split("-")[1:])
    assert "a1b2c3d4" not in a.lower()  # the raw serial is not recoverable from the id


def test_device_id_depends_on_source():
    assert lic.device_id("pi-serial", "abc") != lic.device_id("linux-machine-id", "abc")
    assert lic.device_id("pi-serial", "abc") != lic.device_id("pi-serial", "abd")


@pytest.mark.parametrize("source,raw", [("bios", "x"), ("pi-serial", ""), ("pi-serial", None)])
def test_device_id_rejects_bad_input(source, raw):
    with pytest.raises(ValueError):
        lic.device_id(source, raw)


def test_normalize_device_id():
    assert lic.normalize_device_id(DEVICE.lower()) == DEVICE
    assert lic.normalize_device_id(DEVICE.replace("-", "")) == DEVICE
    assert lic.normalize_device_id("something-else") == "SOMETHINGELSE"
