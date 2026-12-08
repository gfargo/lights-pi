"""host.py: the Pi's commands, the mock host, and keeping both out of app.py."""
import ast
import re
from pathlib import Path

import host as host_module
import pytest
from host import CAPABILITIES, PI_UNITS, Host, MockHost, PiHost, choose_host

CONTROL_SERVER = Path(__file__).resolve().parents[1]


def recorder(output="", success=True):
    commands = []

    def run(command):
        commands.append(command)
        return {"success": success, "output": output, "error": ""}

    return run, commands


# ── PiHost ──

@pytest.mark.parametrize("method,args,expected", [
    ("restart_qlc", (), ["sudo systemctl restart qlcplus-web.service"]),
    ("qlc_status", (), ["systemctl is-active qlcplus-web.service"]),
    ("qlc_active", (), ["systemctl is-active qlcplus-web.service"]),
    ("qlc_started_at", (), ["systemctl show -p ActiveEnterTimestampMonotonic qlcplus-web.service"]),
    ("qlc_package_version", (), ["dpkg-query -W -f='${Version}' qlcplus"]),
    ("unit_state", ("nginx.service",),
     ["systemctl show -p LoadState nginx.service", "systemctl is-active nginx.service"]),
    ("read_log", ("lighting-mcp", 20),
     ["journalctl -u lighting-mcp.service -n 20 --no-pager --output=short-iso"]),
    ("usb_listing", (), ["lsusb"]),
    ("power_flags", (), ["vcgencmd get_throttled"]),
    ("usb_max_current", (), ["vcgencmd get_config usb_max_current_enable"]),
    ("power_log", (), ['journalctl -k -b --no-pager -o short-unix --since "-24 hours" '
                       '-g "Undervoltage detected|Voltage normalised"']),
    ("boot_journals", (), [
        "journalctl -b -1 -n 40 --no-pager -o cat 2>/dev/null",
        "journalctl -k -b 0 --no-pager -o cat 2>/dev/null"
        " | grep -iE 'orphan cleanup|recovering journal|not properly unmounted'"]),
    ("storage_log", (), ["journalctl -k -b --no-pager -o short-unix -p warning"]),
    ("clock_status", (), ["timedatectl show"]),
    ("wifi_status", (), ["nmcli -t -f ACTIVE,SSID,SIGNAL dev wifi"]),
    ("wifi_scan", (), ["sudo -n iw dev wlan0 scan 2>/dev/null"]),
])
def test_pi_commands(method, args, expected):
    run, commands = recorder()
    getattr(PiHost(run), method)(*args)
    assert commands == expected


def test_pi_status_uses_the_configured_service_name():
    run, commands = recorder("active\n")
    assert PiHost(run, service_name="other.service").qlc_status() == (True, "active")
    assert commands == ["systemctl is-active other.service"]


def test_pi_status_when_stopped():
    run, _ = recorder(success=False)
    assert PiHost(run).qlc_status() == (False, "stopped")


def test_pi_off_the_pi_asks_over_ssh_and_can_do_nothing_else():
    run, commands = recorder("QLC+ is running")
    pi = PiHost(run, is_local=lambda: False, lightsctl="/x/lightsctl.sh")
    assert pi.qlc_status() == (True, "running")
    assert commands == ["/x/lightsctl.sh status"]
    assert pi.capabilities() == dict.fromkeys(CAPABILITIES, False)


def test_pi_on_the_pi_can_do_everything():
    assert PiHost(recorder()[0]).capabilities() == dict.fromkeys(CAPABILITIES, True)


def test_pi_reads_the_model_and_supply_from_the_device_tree(tmp_path, monkeypatch):
    model, supply = tmp_path / "model", tmp_path / "max_current"
    model.write_bytes(b"Raspberry Pi 5 Model B Rev 1.0\0")
    supply.write_bytes(b"\x00\x00\x13\x88")
    monkeypatch.setattr(host_module, "MODEL_PATH", str(model))
    monkeypatch.setattr(host_module, "SUPPLY_MAX_CURRENT_PATH", str(supply))
    pi = PiHost(recorder()[0])
    assert pi.pi_model() == "Raspberry Pi 5 Model B Rev 1.0"
    assert pi.supply_max_current() == b"\x00\x00\x13\x88"


def test_pi_without_a_device_tree(tmp_path, monkeypatch):
    monkeypatch.setattr(host_module, "MODEL_PATH", str(tmp_path / "none"))
    monkeypatch.setattr(host_module, "SUPPLY_MAX_CURRENT_PATH", str(tmp_path / "none"))
    pi = PiHost(recorder()[0])
    assert pi.pi_model() == "" and pi.supply_max_current() is None


def test_pi_log_sources_are_its_units():
    assert PiHost(recorder()[0]).log_sources == PI_UNITS
    with pytest.raises(KeyError):
        PiHost(recorder()[0]).read_log("sshd;rm -rf /", 1)


# ── Generic and mock hosts ──

@pytest.mark.parametrize("method", [
    "restart_qlc", "qlc_package_version", "usb_listing", "power_flags", "power_log",
    "storage_log", "clock_status", "wifi_status", "wifi_scan", "usb_max_current",
])
def test_generic_host_says_unavailable(method):
    result = getattr(Host(), method)()
    assert result["success"] is False and result["output"] == ""
    assert "not available" in result["error"]


def test_mock_restart_counts_and_moves_the_start_stamp():
    mock = MockHost()
    before = mock.qlc_started_at()
    assert mock.restart_qlc()["success"] is True
    assert mock.restarts == 1 and mock.qlc_started_at() != before
    assert mock.qlc_status() == (True, "active (mock)")
    assert mock.can("qlc_restart") and not mock.can("rf_scan")


def test_mock_host_runs_no_commands(monkeypatch):
    import subprocess

    def boom(*a, **k):
        raise AssertionError("the mock host ran a command")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    mock = MockHost()
    for name in dir(Host):
        if name.startswith("_") or not callable(getattr(Host, name)):
            continue
        args = {"can": ("logs",), "unit_state": ("x",), "read_log": ("x", 1),
                "start": (boom,)}.get(name, ())
        getattr(mock, name)(*args)


# ── Choosing ──

@pytest.mark.parametrize("env,mock_dmx,expected", [
    ({}, False, "pi"),
    ({}, True, "mock"),
    ({"LIGHTS_HOST": " Pi "}, True, "pi"),
    ({"LIGHTS_HOST": "mock"}, False, "mock"),
])
def test_choose_host(env, mock_dmx, expected):
    assert choose_host(env, mock_dmx) == expected


def test_choose_host_rejects_unknown_names():
    with pytest.raises(ValueError, match="LIGHTS_HOST"):
        choose_host({"LIGHTS_HOST": "toaster"}, False)


# ── app.py stays host-neutral ──

MACHINE_COMMANDS = re.compile(
    r"systemctl|journalctl|vcgencmd|nmcli|timedatectl|dpkg-query|\blsusb$|\biw dev\b|^/proc/|^/sys/|^/dev/tty")


def _code_strings(path: Path):
    """Every string in the module's code (docstrings and comments don't run)."""
    tree = ast.parse(path.read_text())
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            yield node.lineno, node.value


def test_app_has_no_machine_commands():
    found = [(line, text) for line, text in _code_strings(CONTROL_SERVER / "app.py")
             if MACHINE_COMMANDS.search(text)]
    assert found == [], "machine-specific commands belong in host.py"


def test_the_guard_sees_the_commands_in_host_py():
    assert any(MACHINE_COMMANDS.search(text) for _, text in _code_strings(Path(host_module.__file__)))


def test_ui_panels_name_real_capabilities():
    template = (CONTROL_SERVER / "templates" / "index.html").read_text()
    used = set(re.findall(r'class="tool-panel[^>]*data-capability="([^"]+)"', template))
    assert used == {"pi_health", "rf_scan", "logs"}
    assert used <= set(CAPABILITIES)
