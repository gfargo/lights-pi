"""Pre-show check (#143): turn facts about the rig into one verdict.

Pure: app.py gathers the facts (health, power flags, services, Wi-Fi, the
operator's fixture walk) and this module decides what each one means, so
the rules are unit-testable without a Pi.

Each check is {"id", "label", "status", "detail"} with status one of
"ok", "warn", "fail" or "skip" (not measurable here, e.g. on a laptop).
The rig is ready when nothing fails; warnings are listed but don't block.
"""

TEMP_WARN_C = 70.0
TEMP_FAIL_C = 80.0
DISK_WARN_PCT = 90.0
DISK_FAIL_PCT = 97.0
WIFI_WARN = 45          # nmcli signal, 0-100
WIFI_FAIL = 25
DEFAULT_PORT = 5000     # what the Network line names when the server didn't say

# Units that must be running for a show. lighting-mcp is optional: only
# agents need it, so "not installed" is fine and "stopped" is a warning.
REQUIRED_SERVICES = ("qlcplus-web", "lighting-control")
OPTIONAL_SERVICES = ("lighting-mcp",)

WALK_RESULTS = ("pass", "fail")


def _check(cid, label, status, detail):
    return {"id": cid, "label": label, "status": status, "detail": detail}


def check_dmx(health: dict) -> dict:
    device = health.get("dmx_device")
    if device and health.get("dmx_adapter_held") is False:
        return _check("dmx_interface", "DMX interface", "fail",
                      f"QLC+ has lost the DMX adapter ({device}): it was unplugged and plugged back in, "
                      "and the lights get nothing until QLC+ restarts. Hold Reconnect in Show mode, "
                      "or restart QLC+.")
    if device:
        return _check("dmx_interface", "DMX interface", "ok", f"Found ({device})")
    return _check("dmx_interface", "DMX interface", "fail",
                  "No DMX interface found. Check the ENTTEC's USB cable.")


def check_qlc(health: dict, qlc_web: dict | None = None) -> dict:
    """*qlc_web* is the watchdog's view of QLC+'s web port (qlc_watchdog.py)."""
    if not health.get("qlc_ws"):
        if qlc_web and qlc_web.get("wedged"):
            return _check("qlc_link", "QLC+ link", "fail",
                          "Not connected: QLC+ has stopped taking new connections. The server restarts it "
                          "within a couple of minutes (the lights blink), or restart QLC+ now with "
                          "./lightsctl.sh restart.")
        return _check("qlc_link", "QLC+ link", "fail",
                      "Not connected to QLC+. Restart QLC+ with ./lightsctl.sh restart.")
    if not health.get("qlc_bridge_ok", True):
        return _check("qlc_link", "QLC+ link", "fail",
                      "Connected but not answering. Restart the control server.")
    if qlc_web and qlc_web.get("wedged"):
        return _check("qlc_link", "QLC+ link", "warn",
                      "Connected, but QLC+ has stopped taking new connections, so a reconnect would fail. "
                      "Restart QLC+ with ./lightsctl.sh restart before the show (the lights blink).")
    return _check("qlc_link", "QLC+ link", "ok", "Connected and answering")


def check_workspace(health: dict, fixture_count: int) -> dict:
    if not health.get("workspace_loaded"):
        return _check("workspace", "Workspace", "fail", "The workspace file is missing or unreadable.")
    if fixture_count <= 0:
        return _check("workspace", "Workspace", "fail", "The workspace has no fixtures.")
    return _check("workspace", "Workspace", "ok", f"{fixture_count} fixture{'s' if fixture_count != 1 else ''}")


def check_dmx_output(health: dict) -> dict:
    age = health.get("last_dmx_write_age_s")
    if age is None:
        return _check("dmx_output", "DMX output", "warn",
                      "Nothing sent since the server started. The fixture walk will send some.")
    return _check("dmx_output", "DMX output", "ok", f"Last sent {_ago(age)}")


def parse_voltage_events(text: str) -> list:
    """Brown-outs from the kernel log (`journalctl -k -o short-unix`), as
    [{"start": t, "end": t | None}]. The Pi's hwmon driver logs
    "Undervoltage detected!" and "Voltage normalised"; end is None while
    one is still going (or the log was cut)."""
    events: list = []
    for line in (text or "").splitlines():
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        try:
            t = float(parts[0])
        except ValueError:
            continue
        if "Undervoltage detected" in parts[1]:
            events.append({"start": t, "end": None})
        elif "Voltage normalised" in parts[1] and events and events[-1]["end"] is None:
            events[-1]["end"] = t
    return events


def summarize_voltage_events(events: list, now: float) -> dict:
    """Counts for the last hour and day, the longest dip and the latest one."""
    def within(seconds):
        return [e for e in events if now - e["start"] <= seconds]
    day = within(86400)
    lengths = [e["end"] - e["start"] for e in day if e["end"] is not None]
    return {
        "last_hour": len(within(3600)),
        "last_day": len(day),
        "longest_s": round(max(lengths), 1) if lengths else None,
        "last_at": events[-1]["start"] if events else None,
        "ongoing": bool(events) and events[-1]["end"] is None and now - events[-1]["start"] < 600,
    }


def _plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def check_power(power: dict | None, events: dict | None = None) -> dict:
    """*power* is the decoded `vcgencmd get_throttled`; *events* the brown-out
    summary from the kernel log, when it could be read."""
    if power is None:
        return _check("power", "Power", "skip", "Not measurable here")
    issues = set(power.get("issues") or [])
    fix = "Use the official 5.1 V supply and a short cable."
    if "undervoltage_now" in issues:
        return _check("power", "Power", "fail", f"Under-voltage right now. {fix}")
    if issues & {"throttled_now", "freq_capped_now"}:
        return _check("power", "Power", "fail", "The Pi is throttling right now (power or heat).")
    if events and events.get("last_day"):
        if events.get("last_hour"):
            counts = (f"{_plural(events['last_hour'], 'brown-out')} in the last hour, "
                      f"{events['last_day']} in the last day")
        else:
            counts = f"{_plural(events['last_day'], 'brown-out')} in the last day, none in the last hour"
        if events.get("longest_s") is not None:
            counts += f" (longest {events['longest_s']:g} s)"
        return _check("power", "Power", "warn", f"{counts}. {fix}")
    if "undervoltage_since_boot" in issues:
        return _check("power", "Power", "warn",
                      "Under-voltage happened since boot. The supply may brown out during the show.")
    if issues:
        return _check("power", "Power", "warn", "Throttled at some point since boot.")
    return _check("power", "Power", "ok", "No under-voltage since boot")


def check_temperature(temp_c) -> dict:
    if temp_c is None:
        return _check("temperature", "Temperature", "skip", "Not measurable here")
    if temp_c >= TEMP_FAIL_C:
        return _check("temperature", "Temperature", "fail", f"{temp_c:.0f} °C: too hot, it will throttle")
    if temp_c >= TEMP_WARN_C:
        return _check("temperature", "Temperature", "warn", f"{temp_c:.0f} °C: warm, give it some air")
    return _check("temperature", "Temperature", "ok", f"{temp_c:.0f} °C")


def check_disk(disk: dict | None) -> dict:
    if not disk:
        return _check("disk", "Disk space", "skip", "Not measurable here")
    pct, free = disk.get("used_pct"), disk.get("free_gb")
    detail = f"{free} GB free ({pct:.0f}% used)" if pct is not None and free is not None else "Unknown"
    if pct is None:
        return _check("disk", "Disk space", "skip", detail)
    if pct >= DISK_FAIL_PCT:
        return _check("disk", "Disk space", "fail", detail)
    if pct >= DISK_WARN_PCT:
        return _check("disk", "Disk space", "warn", detail)
    return _check("disk", "Disk space", "ok", detail)


def check_services(services: dict | None) -> dict:
    if not services:
        return _check("services", "Services", "skip", "Not measurable here")
    down = [name for name in REQUIRED_SERVICES if services.get(name, "unknown") != "active"]
    if down:
        states = ", ".join(f"{n} {services.get(n, 'unknown')}" for n in down)
        return _check("services", "Services", "fail", f"Not running: {states}")
    soft = [n for n in OPTIONAL_SERVICES if services.get(n) not in (None, "active", "not_installed")]
    if soft:
        return _check("services", "Services", "warn", f"{', '.join(soft)} is stopped (agents can't connect)")
    return _check("services", "Services", "ok", "All running")


def check_wifi(wifi: dict | None, addresses: list, port: int | None = None) -> dict:
    where = f"Open {addresses[0]}:{port or DEFAULT_PORT} on the iPad" if addresses else ""
    if not wifi:
        return _check("network", "Network", "skip", where or "Not measurable here")
    signal, ssid = wifi.get("signal"), wifi.get("ssid") or "Wi-Fi"
    detail = f"{ssid}, signal {signal}%" + (f". {where}" if where else "")
    if signal is None:
        return _check("network", "Network", "warn", f"Not on Wi-Fi. {where}".strip())
    if signal < WIFI_FAIL:
        return _check("network", "Network", "fail", detail)
    if signal < WIFI_WARN:
        return _check("network", "Network", "warn", detail)
    return _check("network", "Network", "ok", detail)


def check_readback(result: dict | None) -> dict:
    """*result*: app._dmx_readback() (probes.readback_verdict plus the channel),
    or None when it wasn't run because the QLC+ link is down."""
    if result is None:
        return _check("dmx_readback", "DMX read-back", "skip", "Not run: the QLC+ link is down")
    detail = result.get("detail") or ""
    if result.get("channel"):
        detail = f"Channel {result['channel']} (unused). {detail}".strip()
    return _check("dmx_readback", "DMX read-back", result.get("status") or "skip", detail)


def check_show_data(report: dict | None) -> dict:
    """*report*: integrity.scan(). Info findings never count."""
    if not report:
        return _check("show_data", "Show data", "skip", "Not checked")
    first = next((f for f in report.get("findings") or [] if f["severity"] == report.get("status")), None)
    detail = report.get("summary") or ""
    if first:
        detail += f". {first['area']}, {first['item']}: {first['message']}"
    return _check("show_data", "Show data", report.get("status") or "skip", detail)


def check_response_times(times: dict | None) -> dict:
    verdict = (times or {}).get("verdict")
    if not verdict:
        return _check("response_times", "Response times", "skip", "No timings yet")
    return _check("response_times", "Response times", verdict["status"], verdict["detail"])


def check_verdict(cid: str, label: str, verdict: dict | None) -> dict:
    """A line from a {"status", "detail"} verdict (system_checks.py)."""
    if not verdict:
        return _check(cid, label, "skip", "Not checked")
    return _check(cid, label, verdict.get("status") or "skip", verdict.get("detail") or "")


def check_walk(fixtures: list, walk: dict) -> dict:
    """*fixtures*: [{id, name}]; *walk*: {fixture_id(str): "pass"|"fail"}."""
    if not fixtures:
        return _check("fixture_walk", "Fixture walk", "skip", "No fixtures")
    failed = [f["name"] for f in fixtures if walk.get(str(f["id"])) == "fail"]
    done = sum(1 for f in fixtures if walk.get(str(f["id"])) in WALK_RESULTS)
    if failed:
        return _check("fixture_walk", "Fixture walk", "fail", f"Didn't respond: {', '.join(failed)}")
    if done < len(fixtures):
        return _check("fixture_walk", "Fixture walk", "warn", f"{done} of {len(fixtures)} fixtures checked")
    return _check("fixture_walk", "Fixture walk", "ok", f"All {len(fixtures)} fixtures responded")


def check_ai_cues(cues: list) -> dict:
    """Timeline cues that ask the AI when they fire (*cues*: {cue_list_id,
    cue_list, index}, not empty). "fix" turns the first into a saved scene."""
    first = cues[0]
    more = f" ({len(cues) - 1} more like it.)" if len(cues) > 1 else ""
    check = _check("ai_cues", "AI cues", "warn",
                   f"Cue {first['index'] + 1} of “{first['cue_list']}” builds its look with AI when it "
                   f"fires; it needs the internet. Make it a saved scene?{more}")
    check["fix"] = {"label": "Make it a saved scene",
                    "url": f"/api/cue_lists/{first['cue_list_id']}/cues/{first['index']}/save_as_scene"}
    return check


def extension_line(line: dict) -> dict:
    """A line an extension added (extensions.preshow_line). It can warn but
    never fail the check: the show's readiness is the core's call."""
    status = line.get("status") if line.get("status") in ("ok", "warn", "skip") else "warn"
    return {**_check(str(line.get("id") or "extension"), str(line.get("label") or "Extension"),
                     status, str(line.get("detail") or "")),
            "extension": line.get("extension")}


def evaluate(facts: dict) -> dict:
    """The whole check. *facts* keys: health, fixtures, walk, power, temp_c,
    disk, services, wifi, addresses, power_events, qlc_web, readback, integrity,
    response_times, power_supply, storage, clock, snapshot, songs (missing ones are treated as unknown;
    power_supply, storage, clock and snapshot add their lines only when the key is present, and
    only a Pi 5 has power_supply; readback None means "not run"; songs adds a line only when a
    timeline has a stored song), ai_cues (a line only when
    there are some), and extensions (lines installed extensions add, warnings at most)."""
    health = facts.get("health") or {}
    fixtures = facts.get("fixtures") or []
    checks = [
        check_dmx(health),
        check_qlc(health, facts.get("qlc_web")),
        check_workspace(health, len(fixtures)),
        check_dmx_output(health),
        *([check_readback(facts.get("readback"))] if "readback" in facts else []),
        *([check_response_times(facts.get("response_times"))] if "response_times" in facts else []),
        *([check_show_data(facts.get("integrity"))] if "integrity" in facts else []),
        check_power(facts.get("power"), facts.get("power_events")),
        *([check_verdict("power_supply", "Power supply", facts["power_supply"])] if "power_supply" in facts else []),
        check_temperature(facts.get("temp_c")),
        check_disk(facts.get("disk")),
        *([check_verdict("sd_card", "SD card", facts["storage"])] if "storage" in facts else []),
        *([check_verdict("clock", "Clock", facts["clock"])] if "clock" in facts else []),
        check_services(facts.get("services")),
        check_wifi(facts.get("wifi"), facts.get("addresses") or [], facts.get("port")),
        *([check_verdict("snapshot", "Snapshot", facts["snapshot"])] if "snapshot" in facts else []),
        *([check_verdict("songs", "Songs", facts["songs"])] if facts.get("songs") else []),
        *([check_ai_cues(facts["ai_cues"])] if facts.get("ai_cues") else []),
        *[extension_line(c) for c in facts.get("extensions") or []],
        check_walk(fixtures, facts.get("walk") or {}),
    ]
    failing = [c for c in checks if c["status"] == "fail"]
    warning = [c for c in checks if c["status"] == "warn"]
    if failing:
        summary = f"Not ready: {len(failing)} problem{'s' if len(failing) != 1 else ''}"
    elif warning:
        summary = f"Ready, with {len(warning)} warning{'s' if len(warning) != 1 else ''}"
    else:
        summary = "Ready"
    return {"ready": not failing, "summary": summary, "checks": checks,
            "problems": [f"{c['label']}: {c['detail']}" for c in failing + warning]}


def parse_nmcli_wifi(output: str) -> dict | None:
    """The active network from `nmcli -t -f ACTIVE,SSID,SIGNAL dev wifi`.
    SSIDs may contain escaped colons ("\\:")."""
    for line in (output or "").splitlines():
        parts, cur, i = [], "", 0
        while i < len(line):
            if line[i] == "\\" and i + 1 < len(line):
                cur += line[i + 1]
                i += 2
                continue
            if line[i] == ":":
                parts.append(cur)
                cur = ""
            else:
                cur += line[i]
            i += 1
        parts.append(cur)
        if len(parts) >= 3 and parts[0] == "yes":
            try:
                signal = int(parts[-1])
            except ValueError:
                signal = None
            return {"ssid": ":".join(parts[1:-1]), "signal": signal}
    return None


def _ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} s ago"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    return f"{seconds // 3600} h ago"
