"""The shell commands the server runs on the Pi, route by route.

Each test records every `execute_command` call and compares the exact list.
The commands (and their order) are what a deployed Pi runs, so a change here
is a change in behaviour on real hardware.
"""
import pytest

SERVICES = ("qlcplus-web", "lighting-control", "lighting-mcp", "nginx", "dmx-monitor")


def _unit_state_commands(*labels):
    out = []
    for label in labels:
        out.append(f"systemctl show -p LoadState {label}.service")
        out.append(f"systemctl is-active {label}.service")
    return out


@pytest.fixture
def pi(flask_client, monkeypatch):
    """(client, app module, commands) with the server on the Pi itself."""
    import app as app_module

    commands: list[str] = []

    def record(command):
        commands.append(command)
        if command.startswith("systemctl show -p LoadState"):
            return {"success": True, "output": "LoadState=loaded\n", "error": ""}
        if command.startswith("systemctl show -p ActiveEnterTimestampMonotonic"):
            return {"success": True, "output": "ActiveEnterTimestampMonotonic=12345\n", "error": ""}
        return {"success": True, "output": "active\n", "error": ""}

    monkeypatch.setattr(app_module, "IS_LOCAL", True)
    monkeypatch.setattr(app_module, "MOCK_DMX", False)
    monkeypatch.setattr(app_module, "execute_command", record)
    monkeypatch.setattr(app_module, "_BOOT_HISTORY_CACHE", None)
    client, _ = flask_client
    return client, app_module, commands


def test_status_checks_the_qlc_unit(pi):
    client, _, commands = pi
    body = client.get("/api/status").get_json()
    assert commands == ["systemctl is-active qlcplus-web.service"]
    assert body["qlc_running"] is True
    assert body["services"]["qlc_service"]["detail"] == "active"


def test_status_off_the_pi_asks_over_ssh(pi, monkeypatch):
    client, app_module, commands = pi
    monkeypatch.setattr(app_module, "IS_LOCAL", False)
    body = client.get("/api/status").get_json()
    assert commands == [f"{app_module.LIGHTSCTL} status"]
    assert body["services"]["qlc_service"]["detail"] == "stopped / unreachable"


def test_journal_tail(pi):
    client, _, commands = pi
    client.get("/api/diagnostics/logs/qlcplus-web?n=7")
    assert commands == ["journalctl -u qlcplus-web.service -n 7 --no-pager --output=short-iso"]


def test_system_info(pi):
    client, _, commands = pi
    body = client.get("/api/diagnostics/system").get_json()
    assert commands == [
        "lsusb",
        "vcgencmd get_throttled",
        "journalctl -b -1 -n 40 --no-pager -o cat 2>/dev/null",
        "journalctl -k -b 0 --no-pager -o cat 2>/dev/null"
        " | grep -iE 'orphan cleanup|recovering journal|not properly unmounted'",
        "dpkg-query -W -f='${Version}' qlcplus",
        *_unit_state_commands("qlcplus-web", "lighting-control", "lighting-mcp", "dmx-monitor"),
    ]
    assert set(body["services"]) == {"qlcplus-web", "lighting-control", "lighting-mcp", "dmx-monitor"}


def test_system_info_off_the_pi_runs_nothing(pi, monkeypatch):
    client, app_module, commands = pi
    monkeypatch.setattr(app_module, "IS_LOCAL", False)
    body = client.get("/api/diagnostics/system").get_json()
    assert commands == []
    assert body["usb"] is None and body["power"] is None and body["boot"] is None
    assert body["qlc"] is None and body["services"] is None


def test_rf_scan(pi):
    client, _, commands = pi
    client.post("/api/diagnostics/rf_scan")
    assert commands == ["sudo -n iw dev wlan0 scan 2>/dev/null"]


@pytest.mark.parametrize("method,path", [
    ("post", "/api/diagnostics/rf_scan"),
    ("get", "/api/diagnostics/logs/nginx"),
    ("post", "/api/workspaces"),
])
def test_pi_only_routes_off_the_pi(pi, monkeypatch, method, path):
    client, app_module, commands = pi
    monkeypatch.setattr(app_module, "IS_LOCAL", False)
    assert getattr(client, method)(path).status_code == 503
    assert commands == []


def test_preshow_system_facts(pi, monkeypatch):
    _, app_module, commands = pi
    monkeypatch.setattr(app_module, "QLC_WATCHDOG_ENABLED", True)
    facts = app_module._preshow_system_facts()
    assert commands == [
        "vcgencmd get_throttled",
        'journalctl -k -b --no-pager -o short-unix --since "-24 hours" '
        '-g "Undervoltage detected|Voltage normalised"',
        *_unit_state_commands("qlcplus-web", "lighting-control", "lighting-mcp"),
        "nmcli -t -f ACTIVE,SSID,SIGNAL dev wifi list --rescan no",
    ]
    assert facts["qlc_web"] is not None


@pytest.mark.parametrize("model,extra", [
    ("Raspberry Pi 3 Model B Rev 1.2", []),
    ("Raspberry Pi 5 Model B Rev 1.0", ["vcgencmd get_config usb_max_current_enable"]),
])
def test_only_a_pi5_is_asked_about_its_supply(pi, monkeypatch, tmp_path, model, extra):
    import host as host_module

    _, app_module, commands = pi
    path = tmp_path / "model"
    path.write_bytes(model.encode() + b"\0")
    monkeypatch.setattr(host_module, "MODEL_PATH", str(path))
    monkeypatch.setattr(host_module, "SUPPLY_MAX_CURRENT_PATH", str(tmp_path / "none"))
    facts = app_module._preshow_system_facts()
    assert [c for c in commands if c.startswith("vcgencmd")] == ["vcgencmd get_throttled", *extra]
    assert ("power_supply" in facts) is bool(extra)


def test_preshow_system_facts_off_the_pi_run_nothing(pi, monkeypatch):
    _, app_module, commands = pi
    monkeypatch.setattr(app_module, "IS_LOCAL", False)
    facts = app_module._preshow_system_facts()
    assert commands == []
    assert facts["services"] is None and facts["wifi"] is None


def test_clock_and_storage_checks(pi):
    _, app_module, commands = pi
    app_module._clock_check()
    app_module._storage_check()
    assert commands == [
        "timedatectl show",
        "journalctl -k -b --no-pager -o short-unix -p warning",
    ]


def test_restart_qlc(pi, monkeypatch):
    _, app_module, commands = pi
    monkeypatch.setattr(app_module, "_ensure_even_master", lambda: 0)
    assert app_module._restart_qlc()["success"] is True
    assert commands == ["sudo systemctl restart qlcplus-web.service"]


def test_restart_qlc_off_the_pi(pi, monkeypatch):
    _, app_module, commands = pi
    monkeypatch.setattr(app_module, "IS_LOCAL", False)
    assert app_module._restart_qlc() == {"success": False, "error": "not local — restart manually"}
    assert commands == []


def test_qlc_start_stamp(pi):
    _, app_module, commands = pi
    assert app_module._qlc_service_started_at() == "12345"
    assert commands == ["systemctl show -p ActiveEnterTimestampMonotonic qlcplus-web.service"]


def test_watchdog_asks_systemd_only_when_the_probe_fails(pi, monkeypatch):
    _, app_module, commands = pi
    monkeypatch.setattr(app_module, "_qlc_watch", app_module.qlc_watchdog.new_state())
    app_module._qlc_watchdog_tick(now=1.0, probe=lambda: True)
    assert commands == []
    app_module._qlc_watchdog_tick(now=2.0, probe=lambda: False)
    assert commands == ["systemctl is-active qlcplus-web.service"]
    assert app_module._qlc_watch["fails"] == 1


# ── The same routes on the mock host ──

@pytest.fixture
def mock_host(flask_client, monkeypatch):
    """(client, host) with the server running as the mock host."""
    import app as app_module
    from host import MockHost

    def no_commands(command):
        raise AssertionError(f"the mock host ran {command!r}")

    host = MockHost()
    monkeypatch.setattr(app_module, "HOST", host)
    monkeypatch.setattr(app_module, "execute_command", no_commands)
    monkeypatch.setattr(app_module, "_ensure_even_master", lambda: 0)
    client, _ = flask_client
    return client, host


def test_status_reports_the_host_and_its_capabilities(mock_host):
    client, _ = mock_host
    body = client.get("/api/status").get_json()
    assert body["host"] == "mock"
    assert body["capabilities"] == {"qlc_restart": True, "logs": False, "pi_health": False, "rf_scan": False}
    assert body["log_sources"] == []
    assert body["services"]["qlc_service"]["ok"] is True


def test_status_on_the_pi_reports_every_capability(pi):
    client, app_module, _ = pi
    body = client.get("/api/status").get_json()
    assert body["host"] == "pi" and all(body["capabilities"].values())
    assert body["log_sources"] == list(app_module.HOST.log_sources)


def test_mock_host_system_info_and_pi_only_routes(mock_host):
    client, _ = mock_host
    body = client.get("/api/diagnostics/system").get_json()
    assert [body[k] for k in ("usb", "power", "boot", "qlc", "services")] == [None] * 5
    assert client.post("/api/diagnostics/rf_scan").status_code == 503
    assert client.get("/api/diagnostics/logs/qlcplus-web").status_code == 400  # no log sources


def test_mock_host_restarts_qlc_without_systemd(mock_host):
    import app as app_module

    _, host = mock_host
    assert app_module._restart_qlc()["success"] is True
    assert host.restarts == 1
