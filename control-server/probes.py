"""Live probes: DMX read-back and response times.

Pure helpers: which channel the read-back test may use, which values it
writes, and what the timings mean. app.py runs the probes (the writes go
through QLC+ on its loop thread) and records the timings.

DMX read-back: write a value to a channel no fixture uses, read QLC+'s
output back, write a second value, read again, then put the channel back.
That proves the server -> QLC+ -> universe path works without anything on
stage moving. It can't see past QLC+: whether the ENTTEC turns the
universe into a DMX signal is the "DMX interface" line (USB) plus the
fixture walk.
"""
UNIVERSE_SIZE = 512

# Response times. The QLC+ call is a getChannelsValues round trip; the hub
# lag is how late a 1 s timer on the web server fires (under eventlet, any
# blocking call stalls every request, so this is where a wedge shows first).
QLC_WARN_MS = 500
QLC_FAIL_MS = 2000
HUB_WARN_MS = 250
HUB_FAIL_MS = 2000
WINDOW_S = 600            # history kept: the last 10 minutes


def pick_test_channel(patched: set, universe_size: int = UNIVERSE_SIZE) -> int | None:
    """The highest channel of the first universe that no fixture uses, so a
    test value lights nothing. None when every channel is patched."""
    for ch in range(universe_size, 0, -1):
        if ch not in patched:
            return ch
    return None


def test_values(current: int) -> tuple[int, int]:
    """Two distinct levels, both different from *current*, with no bits in
    common so a stuck bit can't pass."""
    a, b = 0x5A, 0xA5
    if current in (a, b):
        a, b = 0x3C, 0xC3
    return a, b


def readback_verdict(steps: list, restored: bool | None) -> dict:
    """*steps*: [{"wrote", "read", "ms"}] (read None when QLC+ didn't
    answer). Returns {"status", "detail"}."""
    if not steps:
        return {"status": "fail", "detail": "Nothing was sent."}
    if any(s.get("read") is None for s in steps):
        return {"status": "fail", "detail": "QLC+ didn't answer the read-back. Check the QLC+ link."}
    wrong = [s for s in steps if s["read"] != s["wrote"]]
    worst = max(s.get("ms") or 0 for s in steps)
    if wrong:
        s = wrong[0]
        return {"status": "fail",
                "detail": (f"Wrote {s['wrote']}, QLC+ output {s['read']}. Something else is driving that "
                           "channel, or QLC+ isn't taking commands.")}
    note = "" if restored is not False else " The channel couldn't be put back; it's unpatched, so nothing shows."
    if worst >= QLC_FAIL_MS:
        return {"status": "warn", "detail": f"Read back correctly, but slowly ({worst:.0f} ms).{note}"}
    return {"status": "ok" if restored is not False else "warn",
            "detail": f"Read back {len(steps)} of {len(steps)} values in up to {worst:.0f} ms.{note}"}


def percentile(values: list, pct: float):
    if not values:
        return None
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, round(pct / 100 * (len(ordered) - 1))))
    return ordered[k]


def summarize_samples(samples: list, now: float, window_s: float = WINDOW_S) -> dict:
    """*samples*: [(timestamp, ms)] oldest first. Median, 95th percentile and
    worst over the window, plus when the worst happened."""
    recent = [(t, ms) for t, ms in samples if now - t <= window_s]
    values = [ms for _, ms in recent]
    if not values:
        return {"count": 0, "p50_ms": None, "p95_ms": None, "max_ms": None, "max_ago_s": None}
    t_max, ms_max = max(recent, key=lambda s: s[1])
    return {
        "count": len(values),
        "p50_ms": round(percentile(values, 50), 1),
        "p95_ms": round(percentile(values, 95), 1),
        "max_ms": round(ms_max, 1),
        "max_ago_s": round(now - t_max),
    }


def latency_verdict(qlc: dict, hub: dict, timeouts: int = 0) -> dict:
    """Pre-show line from the two summaries and the QLC+ timeouts counted in
    the window."""
    parts, status = [], "ok"

    def worse(a, b):
        order = {"ok": 0, "skip": 0, "warn": 1, "fail": 2}
        return a if order[a] >= order[b] else b

    if timeouts:
        status = worse(status, "fail" if timeouts >= 3 else "warn")
        parts.append(f"{timeouts} QLC+ call{'s' if timeouts != 1 else ''} timed out")
    if qlc.get("count"):
        p95 = qlc["p95_ms"]
        if p95 >= QLC_FAIL_MS:
            status = worse(status, "fail")
        elif p95 >= QLC_WARN_MS:
            status = worse(status, "warn")
        parts.append(f"QLC+ answers in {qlc['p50_ms']:.0f} ms (95%: {p95:.0f} ms)")
    if hub.get("count"):
        worst = hub["max_ms"]
        if worst >= HUB_FAIL_MS:
            status = worse(status, "fail")
            parts.append(f"the server stalled for {worst / 1000:.1f} s {_ago(hub.get('max_ago_s'))}")
        elif worst >= HUB_WARN_MS:
            status = worse(status, "warn")
            parts.append(f"the server paused for {worst:.0f} ms {_ago(hub.get('max_ago_s'))}")
        else:
            parts.append(f"no server pauses over {HUB_WARN_MS} ms")
    if not parts:
        return {"status": "skip", "detail": "No timings yet"}
    detail = "; ".join(parts)
    return {"status": status, "detail": detail[0].upper() + detail[1:]}


def _ago(seconds) -> str:
    if seconds is None:
        return ""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} s ago"
    return f"{seconds // 60} min ago"
