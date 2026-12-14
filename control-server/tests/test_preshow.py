"""preshow.py: what each fact means for the show, and the overall verdict."""
import preshow as ps
import pytest

HEALTHY = {"dmx_device": "usb:0403:6001", "qlc_ws": True, "qlc_bridge_ok": True,
           "workspace_loaded": True, "last_dmx_write_age_s": 4.0}
FIXTURES = [{"id": 0, "name": "Key"}, {"id": 1, "name": "Fill"}]
GOOD = {
    "health": HEALTHY, "fixtures": FIXTURES, "walk": {"0": "pass", "1": "pass"},
    "power": {"ok": True, "issues": []}, "temp_c": 52.0, "disk": {"free_gb": 9.1, "used_pct": 40.0},
    "services": {"qlcplus-web": "active", "lighting-control": "active", "lighting-mcp": "not_installed"},
    "wifi": {"ssid": "Studio", "signal": 78}, "addresses": ["192.168.1.40"],
}


def _status(report, cid):
    return next(c for c in report["checks"] if c["id"] == cid)["status"]


def test_all_good_is_ready():
    report = ps.evaluate(GOOD)
    assert report["ready"] and report["summary"] == "Ready" and report["problems"] == []
    assert "192.168.1.40:5000" in next(c for c in report["checks"] if c["id"] == "network")["detail"]


# The issue's acceptance cases.
def test_missing_dmx_interface_fails():
    report = ps.evaluate({**GOOD, "health": {**HEALTHY, "dmx_device": False}})
    assert not report["ready"] and _status(report, "dmx_interface") == "fail"
    assert report["problems"][0].startswith("DMX interface")


def test_under_voltage_fails_now_and_warns_since_boot():
    now = ps.evaluate({**GOOD, "power": {"issues": ["undervoltage_now", "undervoltage_since_boot"]}})
    assert _status(now, "power") == "fail" and not now["ready"]
    earlier = ps.evaluate({**GOOD, "power": {"issues": ["undervoltage_since_boot"]}})
    assert _status(earlier, "power") == "warn" and earlier["ready"]
    assert earlier["summary"] == "Ready, with 1 warning"


def test_stopped_service_fails():
    report = ps.evaluate({**GOOD, "services": {**GOOD["services"], "qlcplus-web": "failed"}})
    assert _status(report, "services") == "fail"
    assert "qlcplus-web failed" in report["problems"][0]


def test_stopped_mcp_only_warns():
    report = ps.evaluate({**GOOD, "services": {**GOOD["services"], "lighting-mcp": "inactive"}})
    assert _status(report, "services") == "warn" and report["ready"]


@pytest.mark.parametrize("health,status", [
    ({**HEALTHY, "qlc_ws": False}, "fail"),
    ({**HEALTHY, "qlc_bridge_ok": False}, "fail"),
])
def test_qlc_link(health, status):
    assert _status(ps.evaluate({**GOOD, "health": health}), "qlc_link") == status


def test_workspace_without_fixtures_fails():
    assert _status(ps.evaluate({**GOOD, "fixtures": []}), "workspace") == "fail"


def test_nothing_sent_yet_is_a_warning():
    assert _status(ps.evaluate({**GOOD, "health": {**HEALTHY, "last_dmx_write_age_s": None}}), "dmx_output") == "warn"


@pytest.mark.parametrize("temp,status", [(None, "skip"), (55, "ok"), (72, "warn"), (83, "fail")])
def test_temperature(temp, status):
    assert _status(ps.evaluate({**GOOD, "temp_c": temp}), "temperature") == status


@pytest.mark.parametrize("pct,status", [(50, "ok"), (92, "warn"), (98, "fail")])
def test_disk(pct, status):
    assert _status(ps.evaluate({**GOOD, "disk": {"free_gb": 1, "used_pct": pct}}), "disk") == status


@pytest.mark.parametrize("signal,status", [(80, "ok"), (40, "warn"), (20, "fail"), (None, "warn")])
def test_wifi(signal, status):
    assert _status(ps.evaluate({**GOOD, "wifi": {"ssid": "S", "signal": signal}}), "network") == status


def test_walk_incomplete_warns_and_a_failure_names_the_fixture():
    part = ps.evaluate({**GOOD, "walk": {"0": "pass"}})
    assert _status(part, "fixture_walk") == "warn" and "1 of 2" in part["problems"][0]
    bad = ps.evaluate({**GOOD, "walk": {"0": "pass", "1": "fail"}})
    assert _status(bad, "fixture_walk") == "fail" and "Fill" in bad["problems"][0]


def test_off_the_pi_unknowns_are_skipped_not_failed():
    report = ps.evaluate({"health": HEALTHY, "fixtures": FIXTURES, "walk": {"0": "pass", "1": "pass"}})
    assert report["ready"]
    for cid in ("power", "temperature", "disk", "services", "network"):
        assert _status(report, cid) == "skip"


def test_parse_nmcli():
    out = "no:Neighbour:40\nyes:Studio\\:5G:71\nno::12\n"
    assert ps.parse_nmcli_wifi(out) == {"ssid": "Studio:5G", "signal": 71}
    assert ps.parse_nmcli_wifi("no:Other:30\n") is None
    assert ps.parse_nmcli_wifi("") is None


KERNEL_LOG = """1796042000.10 lights kernel: hwmon hwmon1: Undervoltage detected!
1796042004.60 lights kernel: hwmon hwmon1: Voltage normalised
not a line
1796045999.59 lights kernel: hwmon hwmon1: Undervoltage detected!
1796046001.75 lights kernel: hwmon hwmon1: Voltage normalised
1796048456.07 lights kernel: hwmon hwmon1: Undervoltage detected!
"""


def test_parse_voltage_events():
    events = ps.parse_voltage_events(KERNEL_LOG)
    assert [round(e["end"] - e["start"], 2) for e in events[:2]] == [4.5, 2.16]
    assert events[2]["end"] is None
    assert ps.parse_voltage_events("") == []


def test_stray_normalised_is_ignored():
    assert ps.parse_voltage_events("5 x: Voltage normalised\n") == []


def test_summarize_voltage_events():
    events = ps.parse_voltage_events(KERNEL_LOG)
    s = ps.summarize_voltage_events(events, now=1796048460.0)
    assert s["last_hour"] == 2 and s["last_day"] == 3
    assert s["longest_s"] == 4.5
    assert s["last_at"] == 1796048456.07
    assert s["ongoing"] is True
    assert ps.summarize_voltage_events(events, now=1796048456.07 + 7200)["ongoing"] is False
    assert ps.summarize_voltage_events([], now=1)["last_day"] == 0


def test_power_check_counts_brown_outs():
    events = {"last_hour": 2, "last_day": 39, "longest_s": 6.0, "last_at": 1, "ongoing": False}
    c = ps.check_power({"issues": ["undervoltage_since_boot"]}, events)
    assert c["status"] == "warn"
    assert c["detail"].startswith("2 brown-outs in the last hour, 39 in the last day (longest 6 s)")
    one = ps.check_power({"issues": ["undervoltage_since_boot"]}, {**events, "last_hour": 1})
    assert one["detail"].startswith("1 brown-out in the last hour")
    calm = ps.check_power({"issues": []}, {**events, "last_hour": 0, "longest_s": 6.3})
    assert calm["detail"].startswith("39 brown-outs in the last day, none in the last hour (longest 6.3 s)")
    single = ps.check_power({"issues": []}, {**events, "last_hour": 0, "last_day": 1})
    assert single["detail"].startswith("1 brown-out in the last day, none in the last hour")


def test_power_check_falls_back_without_recent_events():
    quiet = {"last_hour": 0, "last_day": 0, "longest_s": None, "last_at": None, "ongoing": False}
    assert "since boot" in ps.check_power({"issues": ["undervoltage_since_boot"]}, quiet)["detail"]
    assert ps.check_power({"issues": []}, quiet)["status"] == "ok"
    assert ps.check_power({"issues": ["undervoltage_now"]}, {**quiet, "last_day": 3})["status"] == "fail"


def test_qlc_check_warns_when_web_port_is_wedged():
    health = {"qlc_ws": True, "qlc_bridge_ok": True}
    assert ps.check_qlc(health, {"wedged": True})["status"] == "warn"
    assert ps.check_qlc(health, {"wedged": False})["status"] == "ok"
    assert ps.check_qlc(health)["status"] == "ok"
    assert ps.check_qlc({"qlc_ws": False}, {"wedged": True})["status"] == "fail"


def test_qlc_check_explains_a_wedge_when_the_link_is_down():
    c = ps.check_qlc({"qlc_ws": False}, {"wedged": True})
    assert c["status"] == "fail" and "stopped taking new connections" in c["detail"]
    assert "stopped taking" not in ps.check_qlc({"qlc_ws": False}, {"wedged": False})["detail"]


def _detail(report, cid):
    return next(c["detail"] for c in report["checks"] if c["id"] == cid)


def test_network_line_names_the_port_the_server_listens_on():
    assert "192.168.1.40:5000 on the iPad" in _detail(ps.evaluate(GOOD), "network")
    assert "192.168.1.40:8443 on the iPad" in _detail(ps.evaluate({**GOOD, "port": 8443}), "network")
    assert ":8443" in _detail(ps.evaluate({**GOOD, "wifi": None, "port": 8443}), "network")

