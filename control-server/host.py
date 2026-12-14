"""Where the server is running: everything that depends on the machine.

app.py asks one host object (`HOST`) to restart QLC+, read logs and report
the machine's health, so the commands for one kind of machine live here and
nowhere else. A host runs the commands and reads the files; app.py and the
pure modules decide what the output means.

- :class:`PiHost`: a Raspberry Pi install (systemd, journalctl, vcgencmd,
  nmcli, iw). Also covers a workstation pointed at a Pi, where most of it is
  unavailable (``is_local`` is False).
- :class:`MockHost`: ``MOCK_DMX=1`` and tests. Runs nothing.
- ``DesktopHost`` (desktop_host.py): macOS or Linux with no QLC+ service; the
  server runs QLC+ as its own child process.

``LIGHTS_HOST`` picks one by name; without it, mock DMX gets the mock host
and everything else the Pi host.

Command results are ``{"success": bool, "output": str, "error": str}``, the
shape of app.py's ``execute_command``. This module has no Flask, eventlet or
app.py import.
"""
import base64
import copy
import glob
from collections.abc import Callable, Mapping
from pathlib import Path

QLC_UNIT = "qlcplus-web.service"

# The systemd units a Pi install has, by the name the API uses.
PI_UNITS = {
    "qlcplus-web": QLC_UNIT,
    "lighting-control": "lighting-control.service",
    "lighting-mcp": "lighting-mcp.service",
    "nginx": "nginx.service",
    "dmx-monitor": "dmx-monitor.service",
}

USB_SYSFS_ROOT = "/sys/bus/usb/devices"
TTY_SYSFS_ROOT = "/sys/class/tty"
MODEL_PATH = "/proc/device-tree/model"
SUPPLY_MAX_CURRENT_PATH = "/proc/device-tree/chosen/power/max_current"
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"

# Brown-outs: no match makes journalctl exit 1 with nothing on stderr.
POWER_LOG_CMD = ('journalctl -k -b --no-pager -o short-unix --since "-24 hours" '
                 '-g "Undervoltage detected|Voltage normalised"')
STORAGE_LOG_CMD = "journalctl -k -b --no-pager -o short-unix -p warning"

HOST_NAMES = ("pi", "mock", "desktop")

# What a host may or may not be able to do, as /api/status reports it. The UI
# hides what is False.
CAPABILITIES = (
    "qlc_restart",   # the server can restart QLC+
    "logs",          # service logs can be read
    "pi_health",     # power, services, boot history, USB listing
    "rf_scan",       # the machine's own Wi-Fi radio can survey the 2.4 GHz band
)


def choose_host(env: Mapping, mock_dmx: bool) -> str:
    """The host to run as: ``LIGHTS_HOST`` if set, else by mock mode."""
    wanted = (env.get("LIGHTS_HOST") or "").strip().lower()
    if not wanted:
        return "mock" if mock_dmx else "pi"
    if wanted not in HOST_NAMES:
        raise ValueError(f"LIGHTS_HOST={wanted!r}: use one of {', '.join(HOST_NAMES)}")
    return wanted


def basic_auth_headers(user: str, password: str) -> dict:
    """HTTP Basic credentials, for a QLC+ run with ``--web-auth``."""
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def parse_systemd_load_state(output: str) -> str:
    """Extract the value of `LoadState=` from `systemctl show` output.

    `systemctl show -p LoadState <unit>` returns a single key=value line on
    its own line, e.g.:
        LoadState=loaded
        LoadState=not-found
        LoadState=masked

    Returns the value (without the prefix), or an empty string if the line
    is missing / malformed. Pure / testable — no subprocess invocation.
    """
    return parse_systemd_property(output, "LoadState")


def parse_systemd_property(output: str, key: str) -> str:
    """Extract `key=value` from `systemctl show -p <key>` output. Pure."""
    prefix = f"{key}="
    for line in (output or "").splitlines():
        line = line.strip()
        if line.startswith(prefix):
            return line[len(prefix):].strip()
    return ""


def systemd_unit_state(unit: str, exec_fn: Callable[[str], dict]) -> str:
    """Return one of the diagnostic states for a systemd unit:

      - "not_installed"  — unit file is missing (LoadState=not-found)
      - "masked"         — unit file is masked (LoadState=masked)
      - "active"         — running
      - "inactive"       — loaded but stopped
      - "failed"         — start failed
      - "activating" / "deactivating"
      - "unknown"        — couldn't determine

    We check `LoadState` first because `systemctl is-active` returns
    "inactive" for *both* a stopped unit AND a missing unit — which made
    the UI's "lighting-mcp: inactive" warning indistinguishable from
    "you never installed it." Now the UI can render those two cases
    differently.
    """
    load = parse_systemd_load_state(
        exec_fn(f"systemctl show -p LoadState {unit}").get("output") or ""
    )
    if load == "not-found":
        return "not_installed"
    if load == "masked":
        return "masked"
    active = (exec_fn(f"systemctl is-active {unit}").get("output") or "").strip()
    return active or "unknown"


def parse_systemd_units(output: str) -> dict:
    """`systemctl show -p Id -p LoadState -p ActiveState a b c` output (one
    block per unit, blank lines between) -> {unit: {property: value}}. Pure."""
    units: dict = {}
    current: dict = {}
    for line in (output or "").splitlines() + [""]:
        line = line.strip()
        if not line:
            if current.get("Id"):
                units[current["Id"]] = current
            current = {}
            continue
        key, sep, value = line.partition("=")
        if sep:
            current[key] = value.strip()
    return units


def unit_state_from_show(props: dict | None) -> str:
    """The state systemd_unit_state() would give, from one unit's
    `systemctl show` properties."""
    if not props:
        return "unknown"
    if props.get("LoadState") == "not-found":
        return "not_installed"
    if props.get("LoadState") == "masked":
        return "masked"
    return props.get("ActiveState") or "unknown"


def _unavailable(what: str) -> dict:
    return {"success": False, "output": "", "error": f"{what} is not available on this host"}


def _read_first_line(path: str) -> str:
    try:
        return Path(path).read_text().splitlines()[0].strip()
    except Exception:
        return ""


class Host:
    """The interface, with the answers of a machine that can do none of it.

    A subclass overrides what its machine can do and lists it in
    :meth:`capabilities`.
    """

    name = "generic"
    # QLC+ and its workspace files are on this machine.
    is_local = True
    # Services whose state diagnostics report, and logs the API may read:
    # {API name: unit or file}.
    units: Mapping[str, str] = {}
    log_sources: Mapping[str, str] = {}
    usb_sysfs_root = ""
    tty_sysfs_root = ""
    # True when the host starts QLC+ in preview on an unpatched copy of the
    # workspace; otherwise the server unpatches QLC+ over its WebSocket.
    opens_preview_copy = False
    # Set by a host that runs QLC+ itself: its web port and (user, password).
    qlc_port: int | None = None
    qlc_auth: tuple[str, str] | None = None

    def capabilities(self) -> dict:
        return dict.fromkeys(CAPABILITIES, False)

    def can(self, capability: str) -> bool:
        return self.capabilities()[capability]

    # ── The server's own life ──

    def start(self, spawn: Callable[[Callable[[], None]], object]) -> None:
        """Called once as the server starts; *spawn* runs a background loop."""

    def stop(self) -> None:
        """Called as the server stops."""

    def keep_awake(self) -> bool:
        """Hold off idle sleep while the server runs; False if not done."""
        return False

    # ── QLC+ ──

    def restart_qlc(self) -> dict:
        """Make QLC+ load the workspace afresh."""
        return _unavailable("Restarting QLC+")

    def recover_qlc(self) -> dict:
        """QLC+ stopped answering: restart the process."""
        return self.restart_qlc()

    def respawn_qlc(self) -> dict:
        """Start a new QLC+ process, which re-reads what it only reads at
        start, such as fixture definitions."""
        return self.restart_qlc()

    def qlc_process(self) -> dict | None:
        """{"state", "error", "restarts"} when the host runs QLC+ itself."""
        return None

    def qlc_status(self) -> tuple[bool, str]:
        """(running, detail) for /api/status."""
        return False, "unknown"

    def qlc_active(self) -> bool:
        """Is the QLC+ process meant to be answering? For the watchdog."""
        return False

    def qlc_started_at(self) -> str:
        """A stamp that changes iff QLC+ (re)started; "" when unknown."""
        return ""

    def qlc_package_version(self) -> dict:
        return _unavailable("The QLC+ package version")

    # ── Services and logs ──

    def with_runner(self, run: Callable[[str], dict]) -> "Host":
        """This host, running its commands through *run* instead (a caller
        off the eventlet hub passes one that uses the unpatched subprocess).
        A host that runs no commands returns itself."""
        return self

    def unit_state(self, unit: str) -> str:
        return "unknown"

    def unit_states(self, units: Mapping[str, str]) -> dict:
        """{API name: state} for *units* ({API name: unit}), as unit_state()
        gives them."""
        return {label: self.unit_state(unit) for label, unit in units.items()}

    def read_log(self, source: str, lines: int) -> dict:
        """The last *lines* lines of the *source* (a key of log_sources)."""
        return _unavailable("Reading logs")

    # ── Machine health ──

    def uptime_s(self) -> float | None:
        return None

    def boot_id(self) -> str | None:
        """The kernel's id for this boot; a new one means the machine restarted."""
        return None

    def boot_age_s(self) -> float | None:
        """Seconds since QLC+ would last have started dark with the machine,
        for the boot-time look restore."""
        return self.uptime_s()

    def cpu_temp_c(self) -> float | None:
        return None

    def meminfo(self) -> dict:
        """kB values as in /proc/meminfo; {} when unknown."""
        return {}

    def dmx_tty_devices(self) -> list:
        return []

    def usb_listing(self) -> dict:
        """`lsusb` output."""
        return _unavailable("The USB listing")

    def power_flags(self) -> dict:
        """`vcgencmd get_throttled` output."""
        return _unavailable("Power status")

    def power_log(self) -> dict:
        return _unavailable("The power log")

    def pi_model(self) -> str:
        """/proc/device-tree/model; "" when this isn't a Pi."""
        return ""

    def supply_max_current(self) -> bytes | None:
        """The device-tree property saying what the power supply offers, in mA
        (set by the Pi 5's bootloader)."""
        return None

    def usb_max_current(self) -> dict:
        """`vcgencmd get_config usb_max_current_enable` output."""
        return _unavailable("The USB current limit")

    def boot_journals(self) -> tuple[str, str]:
        """(tail of the previous boot, filesystem recovery lines of this one)."""
        return "", ""

    def storage_log(self) -> dict:
        return _unavailable("The kernel log")

    def mounts(self) -> str | None:
        """/proc/mounts text."""
        return None

    def clock_status(self) -> dict:
        """`timedatectl show` output."""
        return _unavailable("The clock status")

    def wifi_status(self) -> dict:
        """`nmcli -t -f ACTIVE,SSID,SIGNAL dev wifi` output."""
        return _unavailable("Wi-Fi status")

    def wifi_scan(self) -> dict:
        """`iw dev wlan0 scan` output."""
        return _unavailable("A Wi-Fi scan")


class PiHost(Host):
    """A Raspberry Pi install: QLC+ is a systemd service.

    *run* runs a shell command. *is_local* says whether QLC+ is on this
    machine; when it isn't (a workstation pointed at a Pi), only the QLC+
    status check works, over SSH through *lightsctl*.
    """

    name = "pi"
    units = PI_UNITS
    log_sources = PI_UNITS
    usb_sysfs_root = USB_SYSFS_ROOT
    tty_sysfs_root = TTY_SYSFS_ROOT

    def __init__(self, run: Callable[[str], dict], *, is_local: Callable[[], bool] = lambda: True,
                 lightsctl: Path | str = "lightsctl.sh", service_name: str = QLC_UNIT):
        self._run = run
        self._is_local = is_local
        self._lightsctl = lightsctl
        self._service_name = service_name

    @property
    def is_local(self) -> bool:
        return self._is_local()

    def capabilities(self) -> dict:
        return dict.fromkeys(CAPABILITIES, bool(self.is_local))

    def restart_qlc(self) -> dict:
        return self._run(f"sudo systemctl restart {QLC_UNIT}")

    def qlc_status(self) -> tuple[bool, str]:
        if self.is_local:
            # Running on the Pi — check systemd directly, no SSH
            result = self._run(f"systemctl is-active {self._service_name}")
            running = result["success"] and "active" in result.get("output", "").strip()
            return running, result.get("output", "").strip() if result["success"] else "stopped"
        # Remote workstation — SSH via lightsctl
        result = self._run(f"{self._lightsctl} status")
        running = result["success"] and "running" in result.get("output", "").lower()
        return running, "running" if running else "stopped / unreachable"

    def qlc_active(self) -> bool:
        return self._run(f"systemctl is-active {QLC_UNIT}")["output"].strip() == "active"

    def qlc_started_at(self) -> str:
        result = self._run(f"systemctl show -p ActiveEnterTimestampMonotonic {QLC_UNIT}")
        return parse_systemd_property(result.get("output", ""), "ActiveEnterTimestampMonotonic")

    def qlc_package_version(self) -> dict:
        return self._run("dpkg-query -W -f='${Version}' qlcplus")

    def with_runner(self, run: Callable[[str], dict]) -> "PiHost":
        other = copy.copy(self)
        other._run = run
        return other

    def unit_state(self, unit: str) -> str:
        return systemd_unit_state(unit, self._run)

    def unit_states(self, units: Mapping[str, str]) -> dict:
        """One `systemctl show` for every unit, rather than two commands each."""
        if not units:
            return {}
        result = self._run("systemctl show -p Id -p LoadState -p ActiveState " + " ".join(units.values()))
        found = parse_systemd_units(result.get("output") or "") if result.get("success") else {}
        return {label: unit_state_from_show(found.get(unit)) for label, unit in units.items()}

    def read_log(self, source: str, lines: int) -> dict:
        unit = self.log_sources[source]
        return self._run(f"journalctl -u {unit} -n {int(lines)} --no-pager --output=short-iso")

    def uptime_s(self) -> float | None:
        try:
            return float(_read_first_line("/proc/uptime").split()[0])
        except Exception:
            return None

    def boot_id(self) -> str | None:
        return _read_first_line(BOOT_ID_PATH) or None

    def cpu_temp_c(self) -> float | None:
        millic = _read_first_line("/sys/class/thermal/thermal_zone0/temp")
        return round(int(millic) / 1000.0, 1) if millic.isdigit() else None

    def meminfo(self) -> dict:
        """Parse /proc/meminfo into kB integers. Returns {} on non-Linux."""
        out: dict = {}
        try:
            for line in Path("/proc/meminfo").read_text().splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0].endswith(":"):
                    key = parts[0][:-1]
                    out[key] = int(parts[1])  # values are in kB
        except Exception:
            return {}
        return out

    def dmx_tty_devices(self) -> list:
        return glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*")

    def usb_listing(self) -> dict:
        return self._run("lsusb")

    def power_flags(self) -> dict:
        return self._run("vcgencmd get_throttled")

    def power_log(self) -> dict:
        return self._run(POWER_LOG_CMD)

    def pi_model(self) -> str:
        return _read_first_line(MODEL_PATH).rstrip("\0")

    def supply_max_current(self) -> bytes | None:
        try:
            return Path(SUPPLY_MAX_CURRENT_PATH).read_bytes()
        except OSError:
            return None

    def usb_max_current(self) -> dict:
        return self._run("vcgencmd get_config usb_max_current_enable")

    def boot_journals(self) -> tuple[str, str]:
        prev = self._run("journalctl -b -1 -n 40 --no-pager -o cat 2>/dev/null")
        kern = self._run(
            "journalctl -k -b 0 --no-pager -o cat 2>/dev/null"
            " | grep -iE 'orphan cleanup|recovering journal|not properly unmounted'"
        )
        return prev.get("output", ""), kern.get("output", "")

    def storage_log(self) -> dict:
        return self._run(STORAGE_LOG_CMD)

    def mounts(self) -> str | None:
        try:
            return Path("/proc/mounts").read_text()
        except OSError:
            return None

    def clock_status(self) -> dict:
        return self._run("timedatectl show")

    def wifi_status(self) -> dict:
        # The cached list: the default (--rescan auto) can start a scan, and a
        # scan on the Pi 3's radio stalls traffic for a moment.
        return self._run("nmcli -t -f ACTIVE,SSID,SIGNAL dev wifi list --rescan no")

    def wifi_scan(self) -> dict:
        return self._run("sudo -n iw dev wlan0 scan 2>/dev/null")


class MockHost(Host):
    """No machine behind it, for MOCK_DMX=1 and tests. Runs nothing.

    QLC+ is always "running", and a restart only counts itself.
    """

    name = "mock"

    def __init__(self):
        self.restarts = 0

    def capabilities(self) -> dict:
        return {**super().capabilities(), "qlc_restart": True}

    def restart_qlc(self) -> dict:
        self.restarts += 1
        return {"success": True, "output": "mock restart", "error": ""}

    def qlc_status(self) -> tuple[bool, str]:
        return True, "active (mock)"

    def qlc_active(self) -> bool:
        return True

    def qlc_started_at(self) -> str:
        return f"mock-{self.restarts}"
