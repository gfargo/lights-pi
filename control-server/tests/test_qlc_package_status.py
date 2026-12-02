"""Pi-health flags QLC+ packages that lack the web-server connection fix.

QLC+ before 4.14.2 stops accepting web connections after its 30th;
lights-pi's own builds ("lightspi" in the version) carry the fix.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import _qlc_package_status  # noqa: E402


@pytest.mark.parametrize("version,fixed", [
    ("4.14.1-1", False),               # Debian/Raspbian trixie
    ("4.12.6-1", False),               # bookworm
    ("4.14.1-1+lightspi1", True),      # our patched 4.14.1
    ("4.14.2-1", True),
    ("4.14.4-0+lightspi1", True),      # our 4.14.4 build
    ("4.14.4-2", True),                # Debian sid
    ("5.3.1-1", True),
    ("1:4.14.1-1", False),             # epoch
    ("4.14.4~rc1-1", True),
])
def test_connection_fix(version, fixed):
    assert _qlc_package_status(version) == {"version": version, "connection_fix": fixed}


@pytest.mark.parametrize("version", ["", None, "  \n"])
def test_not_installed(version):
    assert _qlc_package_status(version) is None


def test_unparseable_version_is_unknown():
    assert _qlc_package_status("git-snapshot") == {"version": "git-snapshot", "connection_fix": None}
