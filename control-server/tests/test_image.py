"""The SD card image (image/) copies units the provisioning scripts write.

A change to a unit in a script has to reach the image too, or a flashed Pi
and a provisioned one behave differently.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
UNITS = ROOT / "image/layer/lights-pi.d/customize.overlay/etc/systemd/system"

# What the scripts fill in, with the values the image uses.
VALUES = {"PI_USER": "pi", "QLC_PORT": "9999", "CONTROL_PORT": "5000", "MCP_PORT": "5001"}


def heredoc(script: str, opener: str) -> str:
    """The body of the heredoc that starts on the first line containing opener."""
    lines = (ROOT / script).read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if opener in line)
    delimiter = re.search(r"<<-?\s*['\"]?(\w+)", lines[start]).group(1)
    end = lines.index(delimiter, start + 1)
    body = "\n".join(lines[start + 1 : end]) + "\n"
    return re.sub(r"\\?\$\{(\w+)\}", lambda m: VALUES[m.group(1)], body)


@pytest.mark.parametrize(
    "unit, script, opener",
    [
        ("qlcplus-web.service", "scripts/provisioning/setup.sh", "<<SERVICE"),
        ("lighting-control.service", "scripts/services/control_server.sh", "cat > /tmp/${SERVICE_NAME}"),
        ("lighting-mcp.service", "scripts/services/mcp_server.sh", "cat > /tmp/${SERVICE_NAME}"),
        ("wifi-watchdog.service", "scripts/lib/wifi.sh", "tee /etc/systemd/system/wifi-watchdog.service"),
        ("wifi-watchdog.timer", "scripts/lib/wifi.sh", "tee /etc/systemd/system/wifi-watchdog.timer"),
    ],
)
def test_unit_matches_the_script(unit, script, opener):
    assert (UNITS / unit).read_text() == heredoc(script, opener)


def test_every_unit_in_the_image_is_checked():
    assert sorted(p.name for p in UNITS.iterdir()) == [
        "lighting-control.service",
        "lighting-mcp.service",
        "qlcplus-web.service",
        "wifi-watchdog.service",
        "wifi-watchdog.timer",
    ]


def test_the_units_run_as_the_image_account():
    config = (ROOT / "image/config/lights-pi.yaml").read_text()
    assert re.search(r"^\s*user1:\s*pi\s*$", config, re.MULTILINE)


def test_one_card_boots_a_pi_4_and_a_pi_5():
    """The Pi 5 layer would make the filesystem with 16 KB blocks."""
    config = (ROOT / "image/config/lights-pi.yaml").read_text()
    assert "rpi-linux-v8" in config
    assert re.search(r'^\s*ext4_mkfs_args: "-F -b 4096"$', config, re.MULTILINE)
