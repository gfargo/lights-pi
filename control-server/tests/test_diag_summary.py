"""The diagnostics summary: diag_summary.py's rules and GET /api/diagnostics/summary."""
import json

import app
import diag_summary as ds
import pytest
from host import PiHost

HEALTHY = {"dmx_device": "usb:0403:6001", "qlc_ws": True, "qlc_bridge_ok": True, "qlc_consecutive_timeouts": 0,
           "workspace_loaded": True, "last_dmx_write_age_s": 4.0}
FAST = {"health": HEALTHY, "fixture_count": 8, "temp_c": 52.04,
        "services": {"qlcplus-web": "active", "lighting-control": "active", "lighting-mcp": "not_installed"},
        "power": {"issues": []}, "power_events": None, "qlc_web": {"wedged": False},
        "response_times": {}, "qlc_restarts": 0}
SLOW = {"disk": {"free_gb": 9.1, "used_pct": 40.0}, "wifi": {"ssid": "Studio", "signal": 78},
        "storage": {"status": "ok", "detail": "Writable", "read_only": False, "errors": {"count": 0},
                    "write_test": {"ms": 12.5}},
        "clock": {"status": "ok", "detail": "Set from the network", "info": {"synced": True}}}
SCAN = {"integrity": {"status": "warn", "summary": "1 warning",
                      "findings": [{"severity": "warn", "area": "Timelines", "item": "Intro", "message": "x"}]}}


# ── Tiers ──

def test_every_tier_is_due_at_first():
    assert ds.due_tiers({}, 1000.0, 60) == ["fast", "slow", "scan"]


def test_tiers_come_due_at_their_own_pace():
    last = {"fast": 0.0, "slow": 0.0, "scan": 0.0}
    assert ds.due_tiers(last, 59.0, 60) == ["fast"]          # a timer waking a second early still counts
    assert ds.due_tiers(last, 29.0, 60) == []
    assert ds.due_tiers(last, 299.0, 60) == ["fast", "slow"]
    assert ds.due_tiers(last, 240.0, 60) == ["fast"]
    assert ds.due_tiers(last, 899.0, 60) == ["fast", "slow", "scan"]


# ── Signals ──

def test_signals_use_the_preshow_rules_and_compact_values():
    out = ds.signals_from_facts({**FAST, **SLOW, **SCAN})
    assert {k: v[0] for k, v in out.items()} == {
        "dmx_interface": "ok", "qlc_link": "ok", "workspace": "ok", "services": "ok", "power": "ok",
        "temperature": "ok", "response_times": "skip", "qlc_restarts": "ok", "disk": "ok", "network": "ok",
        "sd_card": "ok", "clock": "ok", "show_data": "warn"}
    assert out["dmx_interface"][1] == "usb:0403:6001"
    assert out["temperature"][1] == 52.0
    assert out["workspace"][1] == 8
    assert out["disk"][1] == 40.0
    assert out["network"][1] == {"ssid": "Studio", "signal": 78}
    assert out["clock"][1] is True
    assert out["show_data"][1] == {"fail": 0, "warn": 1}
    assert out["sd_card"][1] == {"read_only": False, "errors": 0, "write_ms": 12.5}
    assert out["qlc_link"][1] == {"connected": True, "timeouts": 0, "wedged": False}
    assert out["show_data"][2].startswith("1 warning")      # the Check tab's sentence, for ?detail=1


def test_a_tier_not_gathered_yet_leaves_its_signals_out():
    out = ds.signals_from_facts(FAST)
    assert "disk" not in out and "show_data" not in out and "dmx_interface" in out
    assert ds.signals_from_facts({}) == {}


@pytest.mark.parametrize("facts,signal,status", [
    ({**FAST, "health": {**HEALTHY, "dmx_device": False}}, "dmx_interface", "fail"),
    ({**FAST, "health": {**HEALTHY, "qlc_ws": False}}, "qlc_link", "fail"),
    ({**FAST, "qlc_web": {"wedged": True}}, "qlc_link", "warn"),
    ({**FAST, "services": {"qlcplus-web": "failed", "lighting-control": "active"}}, "services", "fail"),
    ({**FAST, "power": {"issues": ["undervoltage_now"]}}, "power", "fail"),
    ({**FAST, "power_events": {"last_hour": 2, "last_day": 31, "longest_s": 1.2}}, "power", "warn"),
    ({**FAST, "temp_c": 81.0}, "temperature", "fail"),
    ({**FAST, "temp_c": 71.0}, "temperature", "warn"),
    ({**FAST, "services": None}, "services", "skip"),
    ({**FAST, "power": None}, "power", "skip"),
    ({**SLOW, "disk": {"free_gb": 0.2, "used_pct": 98.0}}, "disk", "fail"),
    ({**SLOW, "wifi": {"ssid": "Venue", "signal": 20}}, "network", "fail"),
    ({**SLOW, "wifi": None}, "network", "skip"),
])
def test_signal_statuses(facts, signal, status):
    assert ds.signals_from_facts(facts)[signal][0] == status


def test_power_value_carries_flags_and_brown_out_counts():
    out = ds.signals_from_facts({**FAST, "power": {"issues": ["undervoltage_since_boot", "throttled_since_boot"]},
                                 "power_events": {"last_hour": 0, "last_day": 31}})
    assert out["power"][1] == {"issues": ["throttled_since_boot", "undervoltage_since_boot"],
                               "last_hour": 0, "last_day": 31}
    assert ds.signals_from_facts({**FAST, "power": None})["power"][1] is None


def test_qlc_restarts_warn_within_the_hour():
    assert ds.signals_from_facts(FAST, restarts_last_hour=0)["qlc_restarts"][0] == "ok"
    status, value, detail = ds.signals_from_facts({**FAST, "qlc_restarts": 3}, restarts_last_hour=2)["qlc_restarts"]
    assert status == "warn" and value == {"last_hour": 2, "total": 3} and "2 times" in detail


def test_count_restarts():
    assert ds.count_restarts([], 4, None, 1000.0) == []           # the first reading only sets the base
    assert ds.count_restarts([], 5, 4, 1000.0) == [1000.0]
    assert ds.count_restarts([1000.0], 7, 5, 1100.0) == [1000.0, 1100.0, 1100.0]
    assert ds.count_restarts([1000.0], 7, 7, 1000.0 + 3601) == []  # an hour on, forgotten


# ── The wall clock being set ──

def test_clock_step():
    assert ds.clock_step(None, 5000.0, 100.0) == (0.0, 4900.0)          # the first pass only takes the offset
    assert ds.clock_step(4900.0, 5060.0, 160.0) == (0.0, 4900.0)        # no jump
    assert ds.clock_step(4900.0, 5060.0 + 8e6, 160.0) == (8e6, 4900.0 + 8e6)
    assert ds.clock_step(4900.0, 5057.0, 160.0) == (-3.0, 4897.0)       # a small step back
    # NTP slewing is left until it adds up to CLOCK_JUMP_S, then corrected once.
    assert ds.clock_step(4900.0, 5060.6, 160.0) == (0.0, 4900.0)
    jump, offset = ds.clock_step(4900.0, 5121.2, 220.0)
    assert jump == pytest.approx(1.2) and offset == pytest.approx(4901.2)


def test_restamp_moves_the_wall_times_only():
    signals = {"disk": ["ok", 40.0, 1000], "power": ["warn", None, 1060]}
    moved, checked = ds.restamp(signals, {"fast": 1060.5, "slow": 1000.5}, 5000.0)
    assert moved == {"disk": ["ok", 40.0, 6000], "power": ["warn", None, 6060]}
    assert checked == {"fast": 6060.5, "slow": 6000.5}
    assert signals["disk"] == ["ok", 40.0, 1000]                        # not changed in place
    assert ds.restamp(signals, {}, 0.0) == (signals, {})


# ── Since and seq ──

def test_since_holds_while_the_status_holds():
    first, changed = ds.advance({}, {"temperature": ("ok", 52.0, "")}, 1000.4)
    assert first == {"temperature": ["ok", 52.0, 1000]} and changed == 1
    again, changed = ds.advance(first, {"temperature": ("ok", 55.0, "")}, 1060)
    assert again == {"temperature": ["ok", 55.0, 1000]} and changed == 0      # value moves, since doesn't
    hot, changed = ds.advance(again, {"temperature": ("warn", 71.0, "")}, 1120)
    assert hot == {"temperature": ["warn", 71.0, 1120]} and changed == 1


def test_signals_not_scored_this_pass_are_carried_over():
    prev = {"disk": ["ok", 40.0, 900]}
    out, changed = ds.advance(prev, {"temperature": ("ok", 52.0, "")}, 1000)
    assert out["disk"] == ["ok", 40.0, 900] and changed == 1
    assert prev == {"disk": ["ok", 40.0, 900]}          # not changed in place


def test_worst():
    assert ds.worst({}) == "ok"
    assert ds.worst({"a": ["ok", 1, 0], "b": ["skip", None, 0]}) == "ok"
    assert ds.worst({"a": ["warn", 1, 0], "b": ["ok", None, 0]}) == "warn"
    assert ds.worst({"a": ["warn", 1, 0], "b": ["fail", None, 0]}) == "fail"


def test_payload_shape_and_size():
    signals, _ = ds.advance({}, ds.signals_from_facts({**FAST, **SLOW, **SCAN}), 1733650000)
    state = {"seq": 13, "boot_id": "6c1e", "app_version": "v2.42.0", "signals": signals,
             "checked_at": {"fast": 1733650000.5, "slow": 1733650000.5, "scan": 1733650000.5},
             "details": {"temperature": "52 °C"}}
    show = ds.show_block({"running": True, "cue_stack": {"name": "Sunday service", "cue": "4"}, "cue_lists": []},
                         False, 100)
    body = ds.payload(state, uptime_s=86011.7, show=show)
    assert body["v"] == 1 and body["seq"] == 13 and body["status"] == "warn"
    assert body["uptime_s"] == 86011 and body["clock_synced"] is True and body["boot_id"] == "6c1e"
    assert body["checked_at"] == {"fast": 1733650000, "slow": 1733650000, "scan": 1733650000}
    assert body["signals"]["temperature"] == ["ok", 52.0, 1733650000]
    assert body["show"] == {"running": True, "cue_stack": "Sunday service", "cue": "4", "cue_lists": 0,
                            "blackout": False, "grand_master": 100}
    assert "details" not in body
    assert len(json.dumps(body, separators=(",", ":"))) < 1500      # about 1 KB, as a poller wants
    assert ds.payload(state, uptime_s=None, details=True)["details"] == {"temperature": "52 °C"}


def test_clock_synced_is_unknown_when_the_clock_isnt_measurable():
    signals, _ = ds.advance({}, ds.signals_from_facts({"clock": {"status": "skip", "detail": "", "info": None}}), 1)
    assert ds.payload({"signals": signals}, uptime_s=None)["clock_synced"] is None
    assert ds.payload({"signals": {}}, uptime_s=None)["clock_synced"] is None


# ── The route and the gatherer, through app.py ──

@pytest.fixture
def fresh(monkeypatch):
    monkeypatch.setattr(app, "_diag_summary", app._diag_summary_empty())
    monkeypatch.setattr(app, "DIAG_SUMMARY_INTERVAL_S", 60.0)
    return app.app.test_client()


def _gather(facts):
    def run():
        return {**facts, "_errors": {}, "_cost": {"ms": 1.0, "cpu_ms": 0.5}}
    return run


def test_route_is_503_until_the_first_pass(fresh):
    r = fresh.get("/api/diagnostics/summary")
    assert r.status_code == 503 and r.headers["Retry-After"] == "5"
    assert r.get_json()["v"] == 1 and "error" in r.get_json()


def test_route_answers_from_the_last_pass(fresh):
    app._diag_summary_refresh(1000.0, 1000.0, gather=_gather({**FAST, **SLOW, **SCAN, "boot_id": "b1", "uptime_s": 500.0,
                                                      "app_version": "v9.9.9"}))
    r = fresh.get("/api/diagnostics/summary")
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
    body = r.get_json()
    assert body["boot_id"] == "b1" and body["app_version"] == "v9.9.9" and body["uptime_s"] >= 500
    assert body["signals"]["dmx_interface"] == ["ok", "usb:0403:6001", 1000]
    assert body["signals"]["show_data"][0] == "warn"
    assert set(body["show"]) == {"running", "cue_stack", "cue", "cue_lists", "blackout", "grand_master"}
    assert "details" not in body and "gather" not in body
    detailed = fresh.get("/api/diagnostics/summary?detail=1").get_json()
    assert detailed["details"]["dmx_interface"].startswith("Found")
    assert detailed["gather"] == {"tiers": ["fast", "slow", "scan"], "ms": 1.0, "cpu_ms": 0.5}


def test_only_due_tiers_are_gathered_and_seq_counts_changes(fresh):
    calls = []

    def gather(facts):
        def run():
            calls.append(sorted(facts))
            return {**facts, "_errors": {}}
        return run

    state = app._diag_summary_refresh(1000.0, 1000.0, gather=gather({**FAST, **SLOW, **SCAN}))
    seq0 = state["seq"]
    assert seq0 == len(state["signals"])          # every signal is new on the first pass
    # A minute later, only the fast tier: the slow and scan signals are kept.
    state = app._diag_summary_refresh(1060.0, 1060.0, gather=gather({**FAST, "temp_c": 72.0}))
    assert state["last"]["fast"] == 1060.0 and state["last"]["slow"] == 1000.0
    assert state["signals"]["temperature"] == ["warn", 72.0, 1060] and state["seq"] == seq0 + 1
    assert state["signals"]["disk"] == ["ok", 40.0, 1000]
    # Too soon: nothing is gathered and nothing changes.
    assert app._diag_summary_refresh(1061.0, 1061.0, gather=gather(FAST)) is state
    assert len(calls) == 2


def test_gather_errors_are_logged_on_the_hub_not_raised(fresh, monkeypatch):
    logged = []
    monkeypatch.setattr(app.log, "warning", lambda event, **kw: logged.append((event, kw)))
    app._diag_summary_refresh(1000.0, 1000.0, gather=lambda: {**FAST, "_errors": {"temperature": "OSError: nope"}})
    assert logged == [("diag_summary_gather_failed", {"part": "temperature", "error": "OSError: nope"})]


def test_qlc_restarts_come_from_the_watchdog_and_the_link(fresh, monkeypatch):
    monkeypatch.setattr(app, "_qlc_watch", {**app._qlc_watch, "restarts": 1})
    monkeypatch.setattr(app, "_qlc_loop_restarts", 0)
    app._diag_summary_refresh(1000.0, 1000.0, gather=_gather(FAST))
    monkeypatch.setattr(app, "_qlc_loop_restarts", 1)
    state = app._diag_summary_refresh(1060.0, 1060.0, gather=_gather(FAST))
    assert state["signals"]["qlc_restarts"][:2] == ["warn", {"last_hour": 1, "total": 2}]


SYSTEMCTL = ("Id=qlcplus-web.service\nLoadState=loaded\nActiveState=active\n\n"
             "Id=lighting-control.service\nLoadState=loaded\nActiveState=active\n\n"
             "Id=lighting-mcp.service\nLoadState=not-found\nActiveState=inactive\n")


class FakePi(PiHost):
    """A Pi whose commands answer from a table, and whose files are fixed."""

    def cpu_temp_c(self):
        return 48.5

    def uptime_s(self):
        return 3600.0

    def boot_id(self):
        return "boot-1"

    def mounts(self):
        return "/dev/root / ext4 rw,noatime 0 0\n"

    def dmx_tty_devices(self):
        return []


def _table_runner(commands):
    def run(command):
        commands.append(command)
        for prefix, output in [
            ("vcgencmd get_throttled", "throttled=0x50000"),
            ("systemctl show -p Id", SYSTEMCTL),
            ("nmcli", "no:Other:40\nyes:Studio:78\n"),
            ("timedatectl show", "NTPSynchronized=yes\nNTP=yes\nTimezone=Europe/London\n"),
        ]:
            if command.startswith(prefix):
                return {"success": True, "output": output, "error": ""}
        return {"success": False, "output": "", "error": ""}     # journalctl with no matches
    return run


def test_real_gather_on_a_pi_host(fresh, monkeypatch, tmp_path):
    """The gatherer end to end with a Pi host: one systemctl for the services,
    the commands go through the runner it was given, no QLC+ call, no DMX."""
    commands = []
    monkeypatch.setattr(app, "HOST", FakePi(lambda c: pytest.fail(f"ran {c} through the hub's runner")))
    monkeypatch.setattr(app, "_execute_command_native", _table_runner(commands))
    monkeypatch.setattr(app, "MOCK_DMX", False)
    monkeypatch.setattr(app, "WORKSPACE_DIR", tmp_path)
    monkeypatch.setattr(app, "_qlc_run", lambda *a, **k: pytest.fail("the summary talked to QLC+"))
    dmx_before = app._last_dmx_write_ts
    state = app._diag_summary_refresh(1000.0, 1000.0)
    sig = {k: v[0] for k, v in state["signals"].items()}
    assert sig["services"] == "ok" and state["signals"]["services"][1]["lighting-mcp"] == "not_installed"
    assert sig["power"] == "warn"                       # under-voltage since boot
    assert state["signals"]["temperature"][1] == 48.5
    assert state["signals"]["network"][1] == {"ssid": "Studio", "signal": 78}
    assert state["signals"]["clock"][1] is True and sig["sd_card"] == "ok"
    assert "show_data" in sig and state["boot_id"] == "boot-1"
    assert sum(c.startswith("systemctl") for c in commands) == 1
    assert app._last_dmx_write_ts == dmx_before
    assert not list(tmp_path.glob(".selftest-*"))        # the SD card test cleans up after itself
    # A minute later only the fast tier runs: no Wi-Fi, clock or journal reads.
    commands.clear()
    app._diag_summary_refresh(1060.0, 1060.0)
    assert not any(c.startswith(("nmcli", "timedatectl", "journalctl")) for c in commands)
    assert any(c.startswith("vcgencmd") for c in commands)


def test_mock_host_gathers_without_running_commands(fresh, monkeypatch, tmp_path):
    from host import MockHost
    monkeypatch.setattr(app, "HOST", MockHost())
    monkeypatch.setattr(app, "WORKSPACE_DIR", tmp_path)
    ran = []

    def run(command):       # only the version lookup in a git checkout runs anything
        ran.append(command)
        return {"success": False, "output": "", "error": ""}
    monkeypatch.setattr(app, "_execute_command_native", run)
    state = app._diag_summary_refresh(1000.0, 1000.0)
    assert all(c.startswith("git ") for c in ran)
    assert state["ready"] and state["signals"]["services"][0] == "skip"
    assert state["signals"]["power"][0] == "skip" and state["signals"]["network"][0] == "skip"


def _boot_then_minutes(wall, restarts=0):
    """A first full pass at monotonic 100 with the wall clock at *wall*."""
    return app._diag_summary_refresh(wall, 100.0, gather=_gather({**FAST, **SLOW, **SCAN, "qlc_restarts": restarts}))


def test_a_clock_set_months_forward_restamps_and_keeps_the_schedule(fresh):
    boot_wall, jump = 1_700_000_000.0, 90 * 86400.0
    first = _boot_then_minutes(boot_wall)
    # A minute later NTP has set the clock: only the fast tier is due, not every tier at once.
    state = app._diag_summary_refresh(boot_wall + jump + 60, 160.0, gather=_gather(FAST))
    assert state["last"] == {"fast": 160.0, "slow": 100.0, "scan": 100.0}
    assert state["signals"]["disk"] == ["ok", 40.0, int(boot_wall + jump)]        # carried over, restamped
    assert state["signals"]["temperature"][2] == int(boot_wall + jump)            # re-scored, same status
    assert state["checked_at"] == {"fast": boot_wall + jump + 60, "slow": boot_wall + jump,
                                   "scan": boot_wall + jump}
    assert state["seq"] == first["seq"]                                           # not a status change
    body = fresh.get("/api/diagnostics/summary").get_json()
    assert body["checked_at"]["scan"] == int(boot_wall + jump)
    # Corrected once: the next pass leaves the stamps where they are.
    state = app._diag_summary_refresh(boot_wall + jump + 120, 220.0, gather=_gather(FAST))
    assert state["signals"]["disk"][2] == int(boot_wall + jump)


def test_a_small_step_back_moves_the_stamps_and_skips_nothing(fresh):
    wall = 1_800_000_000.0
    _boot_then_minutes(wall)
    state = app._diag_summary_refresh(wall + 60 - 5, 160.0, gather=_gather({**FAST, "temp_c": 72.0}))
    assert state["last"]["fast"] == 160.0                       # still gathered a minute on
    assert state["signals"]["disk"][2] == int(wall) - 5
    assert state["signals"]["temperature"] == ["warn", 72.0, int(wall) + 55]     # new status, new clock


def test_stamps_hold_when_the_clock_does(fresh):
    wall = 1_800_000_000.0
    _boot_then_minutes(wall)
    state = app._diag_summary_refresh(wall + 60.02, 160.0, gather=_gather(FAST))
    assert state["signals"]["disk"][2] == int(wall) and state["signals"]["temperature"][2] == int(wall)
    assert state["checked_at"]["slow"] == wall


@pytest.mark.parametrize("jump", [90 * 86400.0, -7200.0])
def test_the_restart_window_is_an_hour_whatever_the_clock_does(fresh, monkeypatch, jump):
    monkeypatch.setattr(app, "_qlc_watch", {**app._qlc_watch, "restarts": 0})
    monkeypatch.setattr(app, "_qlc_loop_restarts", 0)
    wall = 1_800_000_000.0
    _boot_then_minutes(wall)
    monkeypatch.setattr(app, "_qlc_loop_restarts", 1)
    app._diag_summary_refresh(wall + 60, 160.0, gather=_gather(FAST))
    later = app._diag_summary_refresh(wall + 120 + jump, 220.0, gather=_gather(FAST))
    assert later["signals"]["qlc_restarts"][1]["last_hour"] == 1
    past = app._diag_summary_refresh(wall + 3761 + jump, 160.0 + 3601, gather=_gather(FAST))
    assert past["signals"]["qlc_restarts"][1]["last_hour"] == 0


def test_the_summary_clock_only_goes_forward():
    first = app._diag_summary_clock()
    assert app._diag_summary_clock() >= first
