"""probes.py: read-back channel choice and verdicts, response-time summaries."""
import probes


def test_pick_test_channel():
    assert probes.pick_test_channel(set()) == 512
    assert probes.pick_test_channel({512, 511}) == 510
    assert probes.pick_test_channel(set(range(1, 513))) is None


def test_test_values_differ_from_current_and_each_other():
    for current in (0, 0x5A, 0xA5, 255):
        a, b = probes.test_values(current)
        assert a != b and current not in (a, b)
        assert a & b == 0


def test_readback_verdicts():
    ok = probes.readback_verdict([{"wrote": 90, "read": 90, "ms": 40}, {"wrote": 165, "read": 165, "ms": 60}], True)
    assert ok["status"] == "ok" and "2 of 2" in ok["detail"]
    wrong = probes.readback_verdict([{"wrote": 90, "read": 0, "ms": 300}], True)
    assert wrong["status"] == "fail" and "Wrote 90, QLC+ output 0" in wrong["detail"]
    silent = probes.readback_verdict([{"wrote": 90, "read": None, "ms": 2000}], None)
    assert silent["status"] == "fail" and "didn't answer" in silent["detail"]
    assert probes.readback_verdict([], None)["status"] == "fail"
    slow = probes.readback_verdict([{"wrote": 1, "read": 1, "ms": 2500}], True)
    assert slow["status"] == "warn"
    unrestored = probes.readback_verdict([{"wrote": 1, "read": 1, "ms": 30}], False)
    assert unrestored["status"] == "warn" and "couldn't be put back" in unrestored["detail"]


def test_summarize_samples_window():
    now = 10_000.0
    samples = [(now - 900, 5000.0)] + [(now - 100 + i, float(i)) for i in range(100)]
    s = probes.summarize_samples(samples, now)
    assert s["count"] == 100 and s["max_ms"] == 99.0 and s["max_ago_s"] == 1
    assert s["p50_ms"] in (49.0, 50.0) and s["p95_ms"] >= 94
    assert probes.summarize_samples([], now)["count"] == 0


def test_latency_verdict():
    quiet = {"count": 10, "p50_ms": 12, "p95_ms": 30, "max_ms": 40, "max_ago_s": 5}
    hub_ok = {"count": 600, "p50_ms": 1, "p95_ms": 3, "max_ms": 20, "max_ago_s": 100}
    v = probes.latency_verdict(quiet, hub_ok)
    assert v["status"] == "ok" and v["detail"].startswith("QLC+ answers in 12 ms")

    slow_qlc = dict(quiet, p95_ms=800)
    assert probes.latency_verdict(slow_qlc, hub_ok)["status"] == "warn"
    assert probes.latency_verdict(dict(quiet, p95_ms=2500), hub_ok)["status"] == "fail"

    paused = dict(hub_ok, max_ms=400, max_ago_s=130)
    v = probes.latency_verdict(quiet, paused)
    assert v["status"] == "warn" and "paused for 400 ms 2 min ago" in v["detail"]
    stalled = dict(hub_ok, max_ms=3200, max_ago_s=12)
    v = probes.latency_verdict(quiet, stalled)
    assert v["status"] == "fail" and "stalled for 3.2 s" in v["detail"]

    assert probes.latency_verdict(quiet, hub_ok, timeouts=1)["status"] == "warn"
    assert probes.latency_verdict(quiet, hub_ok, timeouts=3)["status"] == "fail"
    assert probes.latency_verdict({"count": 0}, {"count": 0})["status"] == "skip"
