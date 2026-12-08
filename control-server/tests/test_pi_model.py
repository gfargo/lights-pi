"""Model detection (Python and the shell helper agree), the Pi 5 power supply
verdict and the RTC charging line setup.sh writes."""
import subprocess
from pathlib import Path

import pi_model
import preshow
import pytest

SHELL_LIB = Path(__file__).resolve().parents[2] / "scripts" / "provisioning" / "pi_model.sh"

MODELS = [
    ("Raspberry Pi 3 Model B Rev 1.2", 3),
    ("Raspberry Pi 3 Model B Plus Rev 1.3", 3),
    ("Raspberry Pi Compute Module 3 Plus Rev 1.0", 3),
    ("Raspberry Pi 4 Model B Rev 1.4", 4),
    ("Raspberry Pi 400 Rev 1.0", 4),
    ("Raspberry Pi Compute Module 4 Rev 1.1", 4),
    ("Raspberry Pi Compute Module 4S Rev 1.0", 4),
    ("Raspberry Pi 5 Model B Rev 1.0", 5),
    ("Raspberry Pi 500 Rev 1.0", 5),
    ("Raspberry Pi 500+ Rev 1.0", 5),
    ("Raspberry Pi Compute Module 5 Lite Rev 1.0", 5),
    ("Raspberry Pi 2 Model B Rev 1.1", 2),
    ("Raspberry Pi Zero 2 W Rev 1.0", None),
    ("Raspberry Pi Model B Rev 2", None),
    ("OrangePi 5", None),
    ("", None),
]


def shell(script: str, *args: str) -> str:
    return subprocess.run(["bash", "-c", f'set -euo pipefail; source "$0"; {script}', str(SHELL_LIB), *args],
                          check=True, capture_output=True, text=True).stdout


@pytest.mark.parametrize("model,generation", MODELS)
def test_generation(model, generation):
    assert pi_model.pi_generation(model) == generation
    assert pi_model.pi_generation(model + "\0") == generation
    assert shell('pi_generation "$1"', model).strip() == ("" if generation is None else str(generation))


def test_generation_without_a_model():
    assert pi_model.pi_generation(None) is None


@pytest.mark.parametrize("raw,expected", [
    (b"\x00\x00\x13\x88", 5000),
    (b"\x00\x00\x0b\xb8", 3000),
    (b"", None),
    (b"5000\n", None),
    (None, None),
])
def test_parse_dt_u32(raw, expected):
    assert pi_model.parse_dt_u32(raw) == expected


@pytest.mark.parametrize("output,expected", [
    ("usb_max_current_enable=1\n", True),
    ("usb_max_current_enable=0\n", False),
    ("vcgencmd: command not found", None),
    ('error=1 error_msg="Command not registered"', None),
    ("", None),
    (None, None),
])
def test_parse_usb_max_current(output, expected):
    assert pi_model.parse_usb_max_current(output) is expected


@pytest.mark.parametrize("max_ma,flag,status,says", [
    (5000, True, "ok", "5 A supply detected"),
    (5000, None, "ok", "5 A"),
    (3000, False, "warn", "600 mA"),
    (3000, False, "warn", "27 W"),
    (None, True, "ok", "Full USB current"),
    (None, False, "warn", "27 W"),
    (None, None, "skip", "didn't say"),
])
def test_supply_verdict(max_ma, flag, status, says):
    verdict = pi_model.supply_verdict(max_ma, flag)
    assert verdict["status"] == status
    assert says in verdict["detail"]


def test_a_forced_usb_limit_does_not_hide_a_3_amp_supply():
    verdict = pi_model.supply_verdict(3000, True)
    assert verdict["status"] == "warn"
    assert "600 mA" not in verdict["detail"]


def test_preshow_has_a_supply_line_only_when_given():
    ids = [c["id"] for c in preshow.evaluate({"power_supply": pi_model.supply_verdict(3000, False)})["checks"]]
    assert ids.index("power_supply") == ids.index("power") + 1
    without = [c["id"] for c in preshow.evaluate({})["checks"]]
    assert "power_supply" not in without and "power" in without


def test_rtc_charging_is_written_once_and_only_for_a_pi5(tmp_path):
    config = tmp_path / "config.txt"
    config.write_text("dtparam=audio=on\n[cm4]\notg_mode=1\n")
    assert "from the next boot" in shell('enable_rtc_charging "$1"', str(config))
    assert "already set" in shell('enable_rtc_charging "$1"', str(config))
    text = config.read_text()
    assert text.count("dtparam=rtc_bbat_vchg=3000000") == 1
    # Under [pi5], and the filter is reset so later appends apply to every model.
    assert text.index("[pi5]") < text.index("dtparam=rtc_bbat_vchg") < text.index("[all]")
    assert text.endswith("[all]\n")
