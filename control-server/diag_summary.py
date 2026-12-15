"""The diagnostics summary: the cheap pre-show checks as compact data.

``GET /api/diagnostics/summary`` is for anything that watches the rig on a
timer (a dashboard, Home Assistant, Uptime Kuma, a script): one small JSON
document, never prose, cheap to ask for as often as it likes.

A background gatherer in app.py collects the facts on a timer, in three
tiers, off the eventlet hub; a request only reads what the gatherer last
found, so asking more often costs nothing. There is no DMX read-back here
(it writes to a channel) and no QLC+ request of its own: the QLC+ line is
the link state the server already tracks.

Each signal is ``[status, value, since]``: the status the pre-show check
would give (``preshow.py``'s rules, so the Check tab and the summary never
disagree), a compact value, and the wall time the status last changed.

A Pi 3 has no real-time clock, so its wall clock can be months behind until
NTP sets it. Tiers and the restart window run on a monotonic clock that
setting the time doesn't move, and when the wall clock parts from it the
wall times already stamped are moved by the same amount (``clock_step``,
``restamp``).
``seq`` counts status changes since the server started, so a watcher can
tell at a glance whether anything moved.

Pure: app.py gathers, this module decides.
"""
import preshow

VERSION = 1

# How often each tier is gathered, in multiples of the base interval
# (DIAG_SUMMARY_INTERVAL_S, one minute by default).
TIERS = {
    "fast": 1,     # DMX interface, QLC+ link, workspace, services, power flags, temperature, timings
    "slow": 5,     # disk, Wi-Fi, SD card, clock, brown-outs in the kernel log
    "scan": 15,    # show data integrity
}

# Which tier each signal's facts come from (for "checked_at").
SIGNAL_TIER = {
    "dmx_interface": "fast", "qlc_link": "fast", "workspace": "fast", "services": "fast",
    "power": "fast", "temperature": "fast", "response_times": "fast", "qlc_restarts": "fast",
    "disk": "slow", "network": "slow", "sd_card": "slow", "clock": "slow",
    "show_data": "scan",
}

RESTART_WINDOW_S = 3600     # QLC+ restarts counted over the last hour
CLOCK_JUMP_S = 1.0          # the wall clock moving this far against the monotonic one means it was set


def due_tiers(last: dict, mono: float, interval: float) -> list:
    """The tiers to gather now. *last*: {tier: when it was last gathered}, on
    the same monotonic clock as *mono*. Half an interval of slack, so a timer that wakes a little early doesn't
    push a tier back a whole interval."""
    return [tier for tier, every in TIERS.items()
            if last.get(tier) is None or mono - last[tier] >= (every - 0.5) * interval]


def count_restarts(times: list, total: int, previous_total: int | None, mono: float) -> list:
    """Restart times (monotonic) within the window. *total* is the running
    count of QLC+ restarts (the watchdog's plus the link's); a rise since
    *previous_total* adds that many restarts at *mono*. The first reading only
    sets the base."""
    kept = [t for t in times if mono - t <= RESTART_WINDOW_S]
    if previous_total is not None and total > previous_total:
        kept += [mono] * (total - previous_total)
    return kept


def clock_step(offset: float | None, now: float, mono: float) -> tuple[float, float]:
    """How far the wall clock has been set since the stamps in use were made.

    *offset* is wall minus monotonic time as those stamps have it (None on the
    first pass). Returns (jump, offset). The jump is 0 and the offset is kept
    until the two clocks part by CLOCK_JUMP_S, so NTP's gradual slewing adds up
    to one correction instead of moving the stamps on every pass."""
    current = now - mono
    if offset is None:
        return 0.0, current
    if abs(current - offset) < CLOCK_JUMP_S:
        return 0.0, offset
    return current - offset, current


def restamp(signals: dict, checked_at: dict, jump: float) -> tuple[dict, dict]:
    """The wall times moved by *jump* seconds: each signal's since and each
    tier's checked_at. Statuses and values are untouched, so it isn't a status
    change."""
    if not jump:
        return signals, checked_at
    return ({sid: [status, value, round(since + jump)] for sid, (status, value, since) in signals.items()},
            {tier: at + jump for tier, at in checked_at.items()})


def _round(v, places=1):
    return None if v is None else round(v, places)


def signals_from_facts(facts: dict, *, restarts_last_hour: int = 0) -> dict:
    """{signal: (status, value, detail)} for whatever *facts* hold. A tier
    not gathered yet leaves its signals out. Facts keys: health,
    fixture_count, services, power, power_events, temp_c, qlc_web,
    response_times, qlc_restarts (fast); disk, wifi, storage, clock (slow);
    integrity (scan)."""
    out: dict = {}

    def put(sid, check, value):
        out[sid] = (check["status"], value, check["detail"])

    if "health" in facts:
        health = facts["health"] or {}
        qlc_web = facts.get("qlc_web")
        put("dmx_interface", preshow.check_dmx(health), health.get("dmx_device") or None)
        put("qlc_link", preshow.check_qlc(health, qlc_web),
            {"connected": bool(health.get("qlc_ws")),
             "timeouts": health.get("qlc_consecutive_timeouts", 0),
             "wedged": bool(qlc_web and qlc_web.get("wedged"))})
        count = facts.get("fixture_count") or 0
        put("workspace", preshow.check_workspace(health, count), count)
    if "services" in facts:
        put("services", preshow.check_services(facts["services"]), facts["services"] or None)
    if "power" in facts:
        power, events = facts["power"], facts.get("power_events")
        value = None
        if power is not None or events:
            value = {"issues": sorted((power or {}).get("issues") or []),
                     "last_hour": (events or {}).get("last_hour"),
                     "last_day": (events or {}).get("last_day")}
        put("power", preshow.check_power(power, events), value)
    if "temp_c" in facts:
        put("temperature", preshow.check_temperature(facts["temp_c"]), _round(facts["temp_c"]))
    if "response_times" in facts:
        times = facts["response_times"] or {}
        put("response_times", preshow.check_response_times(times),
            {"qlc_p95_ms": (times.get("qlc") or {}).get("p95_ms"),
             "hub_p95_ms": (times.get("hub") or {}).get("p95_ms"),
             "qlc_failures": times.get("qlc_failures", 0)})
    if "qlc_restarts" in facts:
        n = restarts_last_hour
        status = "ok" if n == 0 else "warn"
        detail = ("No QLC+ restarts in the last hour" if n == 0 else
                  f"QLC+ restarted {n} time{'s' if n != 1 else ''} in the last hour")
        out["qlc_restarts"] = (status, {"last_hour": n, "total": facts["qlc_restarts"]}, detail)
    if "disk" in facts:
        disk = facts["disk"]
        put("disk", preshow.check_disk(disk), (disk or {}).get("used_pct"))
    if "wifi" in facts:
        wifi = facts["wifi"]
        put("network", preshow.check_wifi(wifi, []),
            {"ssid": wifi.get("ssid"), "signal": wifi.get("signal")} if wifi else None)
    if "storage" in facts:
        storage = facts["storage"] or {}
        put("sd_card", preshow.check_verdict("sd_card", "SD card", facts["storage"]),
            {"read_only": storage.get("read_only"),
             "errors": (storage.get("errors") or {}).get("count"),
             "write_ms": (storage.get("write_test") or {}).get("ms")} if storage else None)
    if "clock" in facts:
        clock = facts["clock"] or {}
        put("clock", preshow.check_verdict("clock", "Clock", facts["clock"]),
            (clock.get("info") or {}).get("synced"))
    if "integrity" in facts:
        report = facts["integrity"] or {}
        findings = report.get("findings") or []
        put("show_data", preshow.check_show_data(facts["integrity"]),
            {"fail": sum(1 for f in findings if f.get("severity") == "fail"),
             "warn": sum(1 for f in findings if f.get("severity") == "warn")} if report else None)
    return out


def advance(previous: dict, current: dict, now: float) -> tuple[dict, int]:
    """Fold freshly scored signals into the last summary's.

    *previous*: {signal: [status, value, since]}; *current*: {signal:
    (status, value, detail)}. A signal keeps its *since* while its status
    holds; a new status starts it at *now*. Signals not in *current* (their
    tier wasn't gathered this time) are carried over unchanged. Returns
    (signals, how many changed status)."""
    signals = {k: list(v) for k, v in previous.items()}
    changed = 0
    for sid, (status, value, _detail) in current.items():
        before = previous.get(sid)
        if before is not None and before[0] == status:
            signals[sid] = [status, value, before[2]]
        else:
            signals[sid] = [status, value, int(now)]
            changed += 1
    return signals, changed


def worst(signals: dict) -> str:
    """The summary's overall status: fail, warn or ok (skips don't count)."""
    statuses = {s[0] for s in signals.values()}
    if "fail" in statuses:
        return "fail"
    if "warn" in statuses:
        return "warn"
    return "ok"


def payload(state: dict, *, uptime_s: float | None, details: bool = False, show: dict | None = None) -> dict:
    """The JSON answer from the gatherer's *state* (see app._diag_summary)."""
    signals = state.get("signals") or {}
    clock = signals.get("clock")
    out = {
        "v": VERSION,
        "seq": state.get("seq", 0),
        "status": worst(signals),
        "boot_id": state.get("boot_id"),
        "uptime_s": None if uptime_s is None else int(uptime_s),
        "clock_synced": None if clock is None or clock[0] == "skip" else bool(clock[1]),
        "app_version": state.get("app_version"),
        "checked_at": {t: (None if v is None else int(v)) for t, v in (state.get("checked_at") or {}).items()},
        "signals": signals,
    }
    if show is not None:
        out["show"] = show
    if details:
        out["details"] = dict(state.get("details") or {})
    return out


def show_block(running: dict, blackout: bool, grand_master_percent) -> dict:
    """What the show is doing, from show_state.running() and the live flags."""
    stack = running.get("cue_stack") or {}
    return {"running": bool(running.get("running")), "cue_stack": stack.get("name"),
            "cue": stack.get("cue"), "cue_lists": len(running.get("cue_lists") or []),
            "blackout": bool(blackout), "grand_master": grand_master_percent}
