"""Tests for the eventlet bridge helpers used to run the QLC+ asyncio loop
safely under gunicorn's eventlet worker (issue #47).

These exercise the *real* eventlet.tpool / eventlet.patcher machinery rather
than mocking eventlet itself — only `app._eventlet_active()`'s "are we under
gunicorn" detection is faked via monkeypatch. We deliberately never call
`eventlet.monkey_patch()` here: it mutates process-wide stdlib module state
(swaps out `threading`, `socket`, etc. for every module that already holds a
reference to them) and cannot be undone within a process, so calling it
would leak into every other test file in this suite.
"""
import asyncio
import collections
import concurrent.futures
import sys
import threading
import time

import app
import pytest


@pytest.fixture(autouse=True)
def _reset_qlc_loop_globals():
    """_qlc_run() and the hub/loop helpers read module-level globals; make sure
    tests don't leak a loop/thread into each other or into unrelated tests."""
    yield
    loop = app._qlc_loop
    if loop is not None and loop.is_running():
        loop.call_soon_threadsafe(loop.stop)
    app._qlc_loop = None
    app._qlc_loop_thread = None
    app._qlc_loop_thread_ident = None
    app._qlc_consecutive_timeouts = 0
    app._qlc_loop_restarts = 0
    app._hub_pending.clear()


# ---------------------------------------------------------------------------
# _eventlet_active
# ---------------------------------------------------------------------------

class TestEventletActive:
    def test_false_when_not_monkey_patched(self):
        assert app._eventlet_active() is False

    def test_true_when_thread_monkey_patched(self, monkeypatch):
        import eventlet.patcher
        monkeypatch.setattr(
            eventlet.patcher, "is_monkey_patched",
            lambda name: name == "thread",
        )
        assert app._eventlet_active() is True

    def test_false_when_eventlet_not_importable(self, monkeypatch):
        # Setting a submodule to None in sys.modules is the standard way to
        # force `import x.y` to raise ImportError without uninstalling it.
        monkeypatch.setitem(sys.modules, "eventlet.patcher", None)
        assert app._eventlet_active() is False


# ---------------------------------------------------------------------------
# _native_threading_module
# ---------------------------------------------------------------------------

class TestNativeThreadingModule:
    def test_returns_stdlib_threading_when_not_eventlet(self, monkeypatch):
        monkeypatch.setattr(app, "_eventlet_active", lambda: False)
        assert app._native_threading_module() is threading

    def test_returns_original_when_eventlet_active(self, monkeypatch):
        monkeypatch.setattr(app, "_eventlet_active", lambda: True)
        native = app._native_threading_module()
        # eventlet.patcher.original() caches its result, so a second call
        # returns the same module object -- the point under test is that
        # _native_threading_module() defers to it instead of the
        # (possibly-patched) `threading` import in app.py.
        import eventlet.patcher
        assert native is eventlet.patcher.original("threading")
        # And it must still be a real, usable threading module.
        event = native.Event()
        event.set()
        assert event.is_set()


# ---------------------------------------------------------------------------
# _qlc_run — dispatch path (direct vs. eventlet.tpool.execute)
# ---------------------------------------------------------------------------

@pytest.fixture
def _running_qlc_loop():
    """A real asyncio loop on a background thread, wired into app's globals
    the same way _start_qlc_loop_sync() would, without going through the
    QLC+ WebSocket connection itself."""
    ready = threading.Event()
    loop_holder = {}

    def _run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop_holder["loop"] = loop
        loop_holder["ident"] = threading.get_ident()
        ready.set()
        loop.run_forever()

    t = threading.Thread(target=_run, daemon=True, name="test-qlc-loop")
    t.start()
    ready.wait(timeout=5)
    loop = loop_holder["loop"]
    app._qlc_loop = loop
    app._qlc_loop_thread = t
    app._qlc_loop_thread_ident = loop_holder["ident"]
    yield loop
    loop.call_soon_threadsafe(loop.stop)


async def _slow_double(x, delay=0.2):
    await asyncio.sleep(delay)
    return x * 2


class TestQlcRunDispatch:
    def test_direct_path_when_not_eventlet(self, monkeypatch, _running_qlc_loop):
        monkeypatch.setattr(app, "_eventlet_active", lambda: False)
        assert app._qlc_run(_slow_double(5, delay=0.01), timeout=2) == 10

    def test_uses_tpool_execute_when_eventlet_active(
        self, monkeypatch, _running_qlc_loop
    ):
        monkeypatch.setattr(app, "_eventlet_active", lambda: True)

        import eventlet.tpool
        calls = []
        real_execute = eventlet.tpool.execute

        def spy_execute(fn, *a, **kw):
            calls.append(fn)
            return real_execute(fn, *a, **kw)

        monkeypatch.setattr(eventlet.tpool, "execute", spy_execute)
        result = app._qlc_run(_slow_double(5, delay=0.01), timeout=2)

        assert result == 10
        # The blocking wait is an original Event.wait, run off the hub.
        assert len(calls) == 1 and getattr(calls[0], "__name__", "") == "wait"

    def test_propagates_coroutine_exception_under_eventlet(
        self, monkeypatch, _running_qlc_loop
    ):
        monkeypatch.setattr(app, "_eventlet_active", lambda: True)

        async def _boom():
            raise RuntimeError("qlc exploded")

        with pytest.raises(RuntimeError, match="qlc exploded"):
            app._qlc_run(_boom(), timeout=2)


# ---------------------------------------------------------------------------
# Concurrency — the actual acceptance criterion from issue #47: two
# concurrent QLC+ calls must run in parallel under the eventlet bridge, not
# serialize behind each other.
# ---------------------------------------------------------------------------

class TestConcurrency:
    def test_concurrent_qlc_run_calls_do_not_serialize(
        self, monkeypatch, _running_qlc_loop
    ):
        # Production concurrency comes from gunicorn's eventlet worker
        # dispatching each request to its own greenthread, all cooperatively
        # scheduled on one native OS thread (the hub thread) -- not from
        # separate real OS threads. eventlet.spawn() is what actually
        # reproduces that; calling _qlc_run() from independent
        # threading.Thread()s instead hangs, because eventlet.tpool.execute()
        # relies on the calling thread's hub to observe the worker's
        # completion signal, and raw OS threads outside eventlet's greenlet
        # scheduling never drive that hub.
        monkeypatch.setattr(app, "_eventlet_active", lambda: True)
        import eventlet

        start = time.monotonic()
        greenthreads = [
            eventlet.spawn(app._qlc_run, _slow_double(i, delay=0.3), timeout=5)
            for i in range(3)
        ]
        results = [gt.wait() for gt in greenthreads]
        elapsed = time.monotonic() - start

        assert results == [0, 2, 4]
        # Serialized, three 0.3s calls would take ~0.9s; run in parallel they
        # should complete close to a single call's duration. Generous
        # threshold to keep this from being flaky under CI load.
        assert elapsed < 0.8, f"expected parallel execution, took {elapsed:.2f}s"


# ---------------------------------------------------------------------------
# _LoopTask / _qlc_submit — the handoff that replaced concurrent.futures.Future
# ---------------------------------------------------------------------------

class TestLoopTask:
    def test_result(self, _running_qlc_loop):
        handle = app._qlc_submit(_slow_double(4, delay=0.01))
        assert handle.wait(2) is True
        assert handle.done()
        assert handle.result() == 8

    def test_exception_propagates(self, _running_qlc_loop):
        async def _boom():
            raise ValueError("bad reply")

        handle = app._qlc_submit(_boom())
        assert handle.wait(2) is True
        with pytest.raises(ValueError, match="bad reply"):
            handle.result()

    def test_cancel_running_task(self, _running_qlc_loop):
        handle = app._qlc_submit(asyncio.sleep(10))
        time.sleep(0.05)
        handle.cancel()
        assert handle.wait(2) is True
        with pytest.raises(asyncio.CancelledError):
            handle.result()

    def test_cancel_before_start_never_runs(self, _running_qlc_loop):
        ran = []

        async def _record():
            ran.append(True)

        # Hold the loop so the submitted start callback queues behind it.
        _running_qlc_loop.call_soon_threadsafe(time.sleep, 0.2)
        handle = app._qlc_submit(_record())
        handle.cancel()
        assert handle.wait(2) is True
        assert ran == []
        with pytest.raises(asyncio.CancelledError):
            handle.result()


# ---------------------------------------------------------------------------
# _off_hub — slow native work (the fixture index scan, #438) off the hub
# ---------------------------------------------------------------------------

class TestOffHub:
    def test_runs_inline_without_eventlet(self):
        assert app._off_hub(threading.get_ident) == threading.get_ident()

    def test_runs_in_the_thread_pool_on_the_hub(self, monkeypatch):
        monkeypatch.setattr(app, "_eventlet_active", lambda: True)
        monkeypatch.setattr(app, "_hub_thread_ident", threading.get_ident())
        assert app._off_hub(threading.get_ident) != threading.get_ident()
        assert app._off_hub(lambda a, b: a + b, 2, 3) == 5

    def test_runs_inline_off_the_hub(self, monkeypatch):
        monkeypatch.setattr(app, "_eventlet_active", lambda: True)
        monkeypatch.setattr(app, "_hub_thread_ident", -1)        # this is not the hub
        assert app._off_hub(threading.get_ident) == threading.get_ident()

    def test_the_fixture_index_is_built_through_it(self):
        assert app.fixture_definitions._build_runner is app._off_hub

    def test_warm_up_reports_the_count(self, monkeypatch, capsys):
        monkeypatch.setattr(app.fixture_definitions, "index_size", lambda: 42)
        app._warm_fixture_index()
        assert "42 definitions" in capsys.readouterr().out

    def test_warm_up_failure_is_reported_not_raised(self, monkeypatch, capsys):
        def boom():
            raise OSError("no library")
        monkeypatch.setattr(app.fixture_definitions, "index_size", boom)
        app._warm_fixture_index()
        assert "no library" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# _qlc_run guard + loop watchdog
# ---------------------------------------------------------------------------

class TestQlcRunWatchdog:
    def test_refuses_to_run_on_the_loop_thread(self, _running_qlc_loop):
        async def _calls_qlc_run_from_loop():
            try:
                app._qlc_run(asyncio.sleep(0), timeout=1)
            except RuntimeError as e:
                return str(e)
            return "no error"

        assert "loop thread" in app._qlc_run(_calls_qlc_run_from_loop(), timeout=2)

    def test_timeouts_with_live_loop_do_not_restart(self, _running_qlc_loop):
        for _ in range(app.QLC_WEDGE_TIMEOUTS):
            with pytest.raises(concurrent.futures.TimeoutError):
                app._qlc_run(asyncio.sleep(5), timeout=0.05)
        # The probe found the loop alive: counter reset, same loop, no restart.
        assert app._qlc_loop is _running_qlc_loop
        assert app._qlc_loop_restarts == 0
        assert app._qlc_consecutive_timeouts == 0

    def test_success_resets_timeout_count(self, _running_qlc_loop):
        with pytest.raises(concurrent.futures.TimeoutError):
            app._qlc_run(asyncio.sleep(5), timeout=0.05)
        assert app._qlc_consecutive_timeouts == 1
        assert app._qlc_run(_slow_double(1, delay=0), timeout=2) == 2
        assert app._qlc_consecutive_timeouts == 0

    def test_wedged_loop_is_replaced(self, _running_qlc_loop):
        wedged = _running_qlc_loop
        # Park the loop thread, standing in for a thread stuck on a lock.
        wedged.call_soon_threadsafe(time.sleep, 4)
        for _ in range(app.QLC_WEDGE_TIMEOUTS):
            with pytest.raises(concurrent.futures.TimeoutError):
                app._qlc_run(asyncio.sleep(0), timeout=0.1)

        assert app._qlc_loop_restarts == 1
        assert app._qlc_loop is not wedged
        assert app._qlc_ws is None  # dropped with the old loop; reconnects lazily
        assert app._qlc_run(_slow_double(3, delay=0), timeout=2) == 6


# ---------------------------------------------------------------------------
# _call_on_hub — keeps the loop thread off green primitives
# ---------------------------------------------------------------------------

class TestCallOnHub:
    def test_runs_inline_off_the_loop_thread(self):
        out = []
        app._call_on_hub(out.append, 1)
        assert out == [1]
        assert len(app._hub_pending) == 0

    def test_defers_from_the_loop_thread_until_drained(self, _running_qlc_loop):
        out = []

        async def _from_loop():
            app._call_on_hub(out.append, "deferred")

        app._qlc_run(_from_loop(), timeout=2)
        # The drainer thread may already have run it; drain whatever is left.
        app._drain_hub_pending()
        assert out == ["deferred"]

    def test_emit_from_loop_thread_reaches_subscribers(self, _running_qlc_loop):
        q = app.EVENT_BUS.subscribe()
        try:
            async def _emit_from_loop():
                app._emit("qlc_reconnect", {"url": "x"})

            app._qlc_run(_emit_from_loop(), timeout=2)
            app._drain_hub_pending()
            event = q.get(timeout=2)
            assert event["type"] == "qlc_reconnect"
        finally:
            app.EVENT_BUS.unsubscribe(q)

    def test_drain_survives_a_failing_call(self, capsys):
        out = []

        def _bad():
            raise RuntimeError("nope")

        app._hub_pending.append((_bad, (), {}))
        app._hub_pending.append((out.append, ("after",), {}))
        assert app._drain_hub_pending() == 2
        assert out == ["after"]
        assert "nope" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# _call_on_hub_in_order — per-source lanes off the drainer (#412)
# ---------------------------------------------------------------------------

class TestHubLanes:
    @pytest.fixture(autouse=True)
    def _clean_lanes(self):
        app._hub_lanes.clear()
        yield
        app._hub_lanes.clear()

    def test_runs_inline_off_the_loop_thread(self):
        out = []
        app._call_on_hub_in_order("midi", out.append, 1)
        assert out == [1]
        assert app._hub_lanes == {}          # an idle lane is retired
        assert len(app._hub_pending) == 0

    def test_defers_from_the_loop_thread_through_the_drainer(self, _running_qlc_loop):
        out = []
        done = threading.Event()

        def record(x):
            out.append(x)
            if len(out) == 3:
                done.set()

        async def _from_loop():
            for x in range(3):
                app._call_on_hub_in_order(("cue_list", 1), record, x)

        app._qlc_run(_from_loop(), timeout=2)
        app._drain_hub_pending()
        assert done.wait(2)
        assert out == [0, 1, 2]

    def test_a_slow_call_holds_up_only_its_own_lane(self):
        release = threading.Event()
        order = []

        def slow():
            release.wait(2)
            order.append("slow")

        # The drainer hands each call to its lane and moves on at once.
        app._hub_lane_put(("cue_list", 1), slow, (), {}, False)
        app._hub_lane_put(("cue_list", 1), order.append, ("after slow",), {}, False)
        app._hub_lane_put("midi", order.append, ("midi",), {}, False)
        deadline = time.monotonic() + 2
        while "midi" not in order and time.monotonic() < deadline:
            time.sleep(0.01)
        assert order == ["midi"]
        release.set()
        while len(order) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert order == ["midi", "slow", "after slow"]

    def test_a_failing_call_does_not_stop_the_lane(self, capsys):
        out = []

        def bad():
            raise RuntimeError("boom")

        app._hub_lane_put("midi", bad, (), {}, True)
        app._call_on_hub_in_order("midi", out.append, "next")
        assert out == ["next"]
        assert "boom" in capsys.readouterr().out

    def test_a_deep_lane_keeps_every_call(self, monkeypatch):
        """A lost note-off or stop is worse than a late one: nothing is dropped."""
        monkeypatch.setattr(app, "HUB_LANE_DEEP", 3)
        warned = []
        monkeypatch.setattr(app.log, "warning", lambda event, **kw: warned.append((event, kw)))
        state = {"queue": collections.deque()}
        app._hub_lanes["midi"] = state         # a busy lane: its worker is elsewhere
        for n in range(7):
            app._hub_lane_put("midi", print, (n,), {}, False)
        assert [args[0] for _fn, args, _kw in state["queue"]] == list(range(7))
        assert [kw["queued"] for event, kw in warned if event == "hub_lane_deep"] == [3, 6]

    def test_a_worker_that_dies_hands_its_lane_on(self):
        """A BaseException out of a call retires the lane; the calls it still
        held, and later ones, run on a fresh worker."""
        out = []

        def dies():
            raise asyncio.CancelledError()

        state = {"queue": collections.deque([(dies, (), {}), (out.append, ("held",), {})])}
        app._hub_lanes["midi"] = state
        with pytest.raises(asyncio.CancelledError):
            app._hub_lane_run("midi", state)
        app._call_on_hub_in_order("midi", out.append, "later")
        deadline = time.monotonic() + 2
        while len(out) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert out == ["held", "later"]
        assert "midi" not in app._hub_lanes

    def test_a_stopped_runs_queued_cues_are_skipped(self):
        fired = []
        app._if_still_running({}, fired.append, "running")
        app._if_still_running({"stopped": True}, fired.append, "stopped")
        assert fired == ["running"]
