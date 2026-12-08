"""Which Raspberry Pi this is, and what its power supply offers.

Pure: host.py reads /proc/device-tree and runs vcgencmd, this module says
what the bytes mean. scripts/provisioning/pi_model.sh holds the same model
rule for provisioning; tests/test_pi_model.py runs both over one table.
"""
import re

# "Raspberry Pi 5 Model B Rev 1.0", "Raspberry Pi 500 Rev 1.0",
# "Raspberry Pi Compute Module 4S Rev 1.0". The first digit is the generation.
_GENERATION_RE = re.compile(r"^Raspberry Pi (?:Compute Module )?([2-9])(?:00\+?|S)?(?=\s|$)")

# What a Pi 5 needs to give its USB ports the full 1.6 A.
PI5_SUPPLY_MA = 5000


def pi_generation(model: str | None) -> int | None:
    """3, 4, 5, ... from /proc/device-tree/model; None for anything else
    (a Zero, an original Pi, or not a Pi at all)."""
    match = _GENERATION_RE.match((model or "").strip("\0 \n\t"))
    return int(match.group(1)) if match else None


def parse_dt_u32(raw: bytes | None) -> int | None:
    """A one-cell device-tree property: four bytes, big-endian."""
    return int.from_bytes(raw, "big") if raw and len(raw) == 4 else None


def parse_usb_max_current(output: str | None) -> bool | None:
    """`vcgencmd get_config usb_max_current_enable` -> is the high USB limit on?"""
    key, sep, value = (output or "").strip().partition("=")
    if not sep or key != "usb_max_current_enable" or value not in ("0", "1"):
        return None
    return value == "1"


def supply_verdict(max_current_ma: int | None, usb_max_current: bool | None) -> dict:
    """Is a Pi 5 on a 5 A supply? {"status", "detail"}.

    *max_current_ma* is what the firmware says the supply offers. The vcgencmd
    flag is only the fallback: config.txt can force it on with a 3 A supply.
    """
    fix = "Use the official 27 W USB-C supply."
    if max_current_ma:
        amps = f"{max_current_ma / 1000:g} A"
        if max_current_ma >= PI5_SUPPLY_MA:
            return {"status": "ok", "detail": f"{amps} supply detected"}
        limit = "" if usb_max_current else " and limits its USB ports (the DMX interface's) to 600 mA"
        return {"status": "warn", "detail": f"No 27 W supply: the Pi 5 sees {amps}{limit}. {fix}"}
    if usb_max_current is None:
        return {"status": "skip", "detail": "The firmware didn't say what the supply offers"}
    if usb_max_current:
        return {"status": "ok", "detail": "Full USB current is on"}
    return {"status": "warn", "detail": "No 27 W supply detected: the Pi 5 limits its USB ports "
                                        f"(the DMX interface's) to 600 mA. {fix}"}
