"""Suite 3 — Cue list playback engine tests with injectable fake clock.

``_run_cue_list_async`` accepts ``now`` and ``sleep`` keyword arguments so
tests can drive time without real wall-clock delays.

What's covered:
  - Out-of-order cues are sorted by at_ms before firing
  - Each cue fires at approximately its at_ms (verified via fake clock)
  - A cue that raises does not abort remaining cues (fault-tolerant engine)
  - asyncio.CancelledError propagates cleanly (stop_cue_list path)
  - The _active_cue_lists registry is cleaned up on completion and cancellation

What's out of scope here:
  - pause / resume / seek — the engine has no such feature (deferred, see
    https://github.com/gfargo/lights-pi/issues/24 follow-up)
"""
import asyncio

import pytest


def _make_fake_clock():
    """Return (fake_now, fake_sleep) sharing a virtual clock (seconds)."""
    virtual = [0.0]

    def fake_now():
        return virtual[0]

    async def fake_sleep(seconds):
        virtual[0] += seconds

    return fake_now, fake_sleep, virtual


# ---------------------------------------------------------------------------
# Ordering and timing
# ---------------------------------------------------------------------------

class TestCueOrdering:
    def test_out_of_order_input_is_sorted(self, monkeypatch):
        """Cues given in reverse at_ms order fire in chronological order."""
        import app as app_module

        fired_actions = []
        monkeypatch.setattr(
            app_module, "execute_lighting_action",
            lambda action_data, target_groups=None, **kw: fired_actions.append(action_data["action"]),
        )

        fake_now, fake_sleep, _ = _make_fake_clock()
        cues = [
            {"at_ms": 3000, "action": "c", "parameters": {}},
            {"at_ms": 1000, "action": "a", "parameters": {}},
            {"at_ms": 2000, "action": "b", "parameters": {}},
        ]

        asyncio.run(app_module._run_cue_list_async(
            1, cues, now=fake_now, sleep=fake_sleep,
        ))

        assert fired_actions == ["a", "b", "c"]

    def test_cues_fire_at_correct_virtual_time(self, monkeypatch):
        """Each cue fires when the virtual clock reaches its at_ms."""
        import app as app_module

        fired_at: list[tuple[str, int]] = []  # (action, virtual_ms_when_fired)

        fake_now, fake_sleep, virtual = _make_fake_clock()

        def record_execute(action_data, target_groups=None, source=None, **kw):
            fired_at.append((action_data["action"], round(virtual[0] * 1000)))

        monkeypatch.setattr(app_module, "execute_lighting_action", record_execute)

        cues = [
            {"at_ms": 500,  "action": "a", "parameters": {}},
            {"at_ms": 2000, "action": "b", "parameters": {}},
            {"at_ms": 3500, "action": "c", "parameters": {}},
        ]

        asyncio.run(app_module._run_cue_list_async(
            2, cues, now=fake_now, sleep=fake_sleep,
        ))

        assert len(fired_at) == 3
        assert fired_at[0] == ("a",  500)
        assert fired_at[1] == ("b", 2000)
        assert fired_at[2] == ("c", 3500)

    def test_zero_at_ms_fires_immediately(self, monkeypatch):
        """A cue at at_ms=0 fires without any sleep."""
        import app as app_module

        sleep_calls: list[float] = []
        fired_actions: list[str] = []

        fake_now, _, _ = _make_fake_clock()

        async def tracking_sleep(seconds):
            sleep_calls.append(seconds)

        monkeypatch.setattr(
            app_module, "execute_lighting_action",
            lambda action_data, target_groups=None, **kw: fired_actions.append(action_data["action"]),
        )

        cues = [{"at_ms": 0, "action": "instant", "parameters": {}}]

        asyncio.run(app_module._run_cue_list_async(
            3, cues, now=fake_now, sleep=tracking_sleep,
        ))

        assert fired_actions == ["instant"]
        assert sleep_calls == []  # no sleep needed for at_ms == 0


# ---------------------------------------------------------------------------
# Fault tolerance
# ---------------------------------------------------------------------------

class TestFaultTolerance:
    def test_failing_cue_does_not_abort_remaining(self, monkeypatch):
        """A cue that raises must not prevent subsequent cues from firing."""
        import app as app_module

        fired_actions: list[str] = []

        def selective_execute(action_data, target_groups=None, source=None, **kw):
            if action_data["action"] == "bad":
                raise RuntimeError("simulated cue failure")
            fired_actions.append(action_data["action"])

        monkeypatch.setattr(app_module, "execute_lighting_action", selective_execute)

        fake_now, fake_sleep, _ = _make_fake_clock()
        cues = [
            {"at_ms": 100, "action": "before", "parameters": {}},
            {"at_ms": 200, "action": "bad",    "parameters": {}},
            {"at_ms": 300, "action": "after",  "parameters": {}},
        ]

        asyncio.run(app_module._run_cue_list_async(
            10, cues, now=fake_now, sleep=fake_sleep,
        ))

        assert fired_actions == ["before", "after"]

    def test_all_cues_fire_when_first_raises(self, monkeypatch):
        """Even if the very first cue fails, later ones still run."""
        import app as app_module

        fired_actions: list[str] = []
        call_count = [0]

        def first_raises(action_data, target_groups=None, source=None, **kw):
            call_count[0] += 1
            if call_count[0] == 1:
                raise ValueError("first cue boom")
            fired_actions.append(action_data["action"])

        monkeypatch.setattr(app_module, "execute_lighting_action", first_raises)

        fake_now, fake_sleep, _ = _make_fake_clock()
        cues = [
            {"at_ms": 0,   "action": "x", "parameters": {}},
            {"at_ms": 100, "action": "y", "parameters": {}},
            {"at_ms": 200, "action": "z", "parameters": {}},
        ]

        asyncio.run(app_module._run_cue_list_async(
            11, cues, now=fake_now, sleep=fake_sleep,
        ))

        assert fired_actions == ["y", "z"]


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------

class TestCancellation:
    def test_cancelled_error_propagates(self, monkeypatch):
        """CancelledError escapes the cue engine so the task can be stopped."""
        import app as app_module

        monkeypatch.setattr(
            app_module, "execute_lighting_action",
            lambda *a, **kw: None,
        )

        fake_now, _, _ = _make_fake_clock()

        async def instant_cancel(seconds):
            raise asyncio.CancelledError

        cues = [{"at_ms": 500, "action": "a", "parameters": {}}]

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(app_module._run_cue_list_async(
                20, cues, now=fake_now, sleep=instant_cancel,
            ))

    def test_registry_cleaned_up_after_cancellation(self, monkeypatch):
        """_active_cue_lists must not retain the entry after CancelledError."""
        import app as app_module

        monkeypatch.setattr(
            app_module, "execute_lighting_action",
            lambda *a, **kw: None,
        )

        fake_now, _, _ = _make_fake_clock()

        async def instant_cancel(seconds):
            raise asyncio.CancelledError

        cues = [{"at_ms": 500, "action": "a", "parameters": {}}]

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(app_module._run_cue_list_async(
                21, cues, now=fake_now, sleep=instant_cancel,
            ))

        assert 21 not in app_module._active_cue_lists

    def test_registry_cleaned_up_after_completion(self, monkeypatch):
        """_active_cue_lists is cleared once all cues have fired."""
        import app as app_module

        monkeypatch.setattr(
            app_module, "execute_lighting_action",
            lambda *a, **kw: None,
        )

        fake_now, fake_sleep, _ = _make_fake_clock()
        cues = [{"at_ms": 100, "action": "a", "parameters": {}}]

        asyncio.run(app_module._run_cue_list_async(
            30, cues, now=fake_now, sleep=fake_sleep,
        ))

        assert 30 not in app_module._active_cue_lists


# ---------------------------------------------------------------------------
# Transport (#142): pause, resume, start from a point, external clock
# ---------------------------------------------------------------------------

def _scripted_clock(script):
    """A fake clock whose sleep also runs *script* actions once the virtual
    time passes them: [(at_seconds, fn(now)), ...]."""
    virtual = [0.0]
    pending = sorted(script, key=lambda item: item[0])

    def fake_now():
        return virtual[0]

    async def fake_sleep(seconds):
        virtual[0] += seconds
        while pending and pending[0][0] <= virtual[0] + 1e-9:
            _, fn = pending.pop(0)
            fn(virtual[0])
        if virtual[0] > 600:
            raise RuntimeError("runaway test clock")

    return fake_now, fake_sleep, virtual


SHOW = [
    {"at_ms": 0, "action": "activate_scene", "parameters": {"scene": "A"}},
    {"at_ms": 10_000, "action": "strobe", "parameters": {"rate": 5}},
    {"at_ms": 20_000, "action": "activate_scene", "parameters": {"scene": "B"}},
    {"at_ms": 30_000, "action": "activate_scene", "parameters": {"scene": "C"}},
]


def _recorder(monkeypatch, virtual):
    import app as app_module
    fired = []

    def record(action_data, target_groups=None, source=None, **kw):
        label = action_data["parameters"].get("scene") or action_data["action"]
        fired.append((label, round(virtual[0], 2)))

    monkeypatch.setattr(app_module, "execute_lighting_action", record)
    return fired


class TestTransport:
    def _entry(self, app_module, at_ms=0, **kw):
        return {"clock": app_module.cue_transport.new_clock(at_ms, 0.0), **kw}

    def test_pause_holds_and_resume_carries_on(self, monkeypatch):
        import app as app_module
        ct = app_module.cue_transport
        entry = None

        def do_pause(now):
            entry["clock"] = ct.pause(entry["clock"], now)

        def do_resume(now):
            entry["clock"] = ct.resume(entry["clock"], now)

        fake_now, fake_sleep, virtual = _scripted_clock([(15.0, do_pause), (60.0, do_resume)])
        fired = _recorder(monkeypatch, virtual)
        entry = self._entry(app_module)
        asyncio.run(app_module._run_cue_list_async(40, SHOW, now=fake_now, sleep=fake_sleep, entry=entry))

        labels = [f[0] for f in fired]
        # Paused at 15 s for 45 s: B (20 s into the list) fires at 65 s of wall time.
        assert labels == ["A", "strobe", "A", "strobe", "B", "C"]   # resume re-applies the look
        assert fired[4] == ("B", 65.0) and fired[5] == ("C", 75.0)

    def test_runs_on_to_the_end_of_the_song(self, monkeypatch):
        # The last cue at 30 s, the song 50 s long: the run stays registered
        # (and the page keeps playing) until the song ends.
        import app as app_module
        fake_now, fake_sleep, virtual = _scripted_clock([])
        _recorder(monkeypatch, virtual)
        entry = self._entry(app_module, end_ms=50_000)
        app_module._active_cue_lists[42] = entry
        try:
            asyncio.run(app_module._run_cue_list_async(42, SHOW, now=fake_now, sleep=fake_sleep, entry=entry))
        finally:
            app_module._active_cue_lists.pop(42, None)
        assert 50.0 <= virtual[0] < 51.0

    def test_without_a_song_ends_at_the_last_cue(self, monkeypatch):
        import app as app_module
        fake_now, fake_sleep, virtual = _scripted_clock([])
        _recorder(monkeypatch, virtual)
        entry = self._entry(app_module)
        asyncio.run(app_module._run_cue_list_async(43, SHOW, now=fake_now, sleep=fake_sleep, entry=entry))
        assert virtual[0] == 30.0

    def test_start_from_a_point(self, monkeypatch):
        import app as app_module
        fake_now, fake_sleep, virtual = _scripted_clock([])
        fired = _recorder(monkeypatch, virtual)
        entry = self._entry(app_module, at_ms=25_000)
        asyncio.run(app_module._run_cue_list_async(41, SHOW, now=fake_now, sleep=fake_sleep, entry=entry))
        assert fired == [("B", 0.0), ("C", 5.0)]       # B's look at once, C on time

    def test_seek_back_while_playing(self, monkeypatch):
        import app as app_module
        ct = app_module.cue_transport
        entry = None

        def jump(now):
            entry["clock"] = ct.seek(entry["clock"], 12_000, now)

        fake_now, fake_sleep, virtual = _scripted_clock([(22.0, jump)])
        fired = _recorder(monkeypatch, virtual)
        entry = self._entry(app_module)
        asyncio.run(app_module._run_cue_list_async(42, SHOW, now=fake_now, sleep=fake_sleep, entry=entry))
        assert [f[0] for f in fired] == ["A", "strobe", "B", "A", "strobe", "B", "C"]
        assert fired[5] == ("B", 30.0)                  # 8 s after jumping to 12 s

    def test_external_clock_holds_when_quiet_and_does_not_end(self, monkeypatch):
        import app as app_module
        ct = app_module.cue_transport
        entry = None

        def tick(pos_s):
            def fn(now):
                entry["last_ext"] = now
                clock = entry["clock"]
                if abs(ct.position(clock, now) - pos_s * 1000) > app_module.CUE_LIST_EXTERNAL_JUMP_MS:
                    entry["clock"] = ct.seek(clock, pos_s * 1000, now, paused=False)
                else:
                    entry["clock"] = ct.retime(clock, pos_s * 1000, now)
            return fn

        def cancel(now):
            raise asyncio.CancelledError

        # The source plays 0-5 s, goes quiet (paused), then scrubs to 31 s.
        script = [(t, tick(t)) for t in (1.0, 2.0, 3.0, 4.0, 5.0)] + [(20.0, tick(31.0)), (25.0, cancel)]
        fake_now, fake_sleep, virtual = _scripted_clock(script)
        fired = _recorder(monkeypatch, virtual)
        entry = self._entry(app_module, external=True, last_ext=0.0)
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(app_module._run_cue_list_async(43, SHOW, now=fake_now, sleep=fake_sleep, entry=entry))
        assert fired[0] == ("A", 0.0)
        assert ("strobe", 10.0) not in fired              # it held instead of running on
        assert fired[-1] == ("C", 20.0)                   # the scrub landed on C within one message
        assert entry["clock"]["paused"]                   # quiet again after the scrub: holding
