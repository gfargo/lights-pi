"""A QLC+ reply that arrives after its caller gave up goes nowhere, not to
the next caller (#425).

QLC+ answers every API request, one reply each, in order. These tests run
the real reader (_qlc_reader) on a fake socket whose replies the test
releases by hand."""
import asyncio
import threading
import time

import pytest


class FakeSocket:
    def __init__(self):
        self.sent = []
        self.inbox = None

    async def send(self, cmd):
        self.sent.append(cmd)

    def reply(self, msg):
        self.inbox.put_nowait(msg)

    def __aiter__(self):
        return self

    async def __anext__(self):
        msg = await self.inbox.get()
        if msg is None:
            raise StopAsyncIteration
        return msg

    async def close(self):
        pass


@pytest.fixture
def qlc(monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, "MOCK_DMX", False)
    monkeypatch.setattr(app_module, "_qlc_pending_responses", {})
    monkeypatch.setattr(app_module, "_qlc_ws_lock", None)
    monkeypatch.setattr(app_module, "_qlc_ws", None)
    current = {}

    async def ensure():
        return current["ws"]

    monkeypatch.setattr(app_module, "_ensure_qlc_ws", ensure)

    def run(body):
        async def main():
            app_module._qlc_ws_lock = asyncio.Lock()
            readers = []

            def connect():
                ws = FakeSocket()
                ws.inbox = asyncio.Queue()
                current["ws"] = ws
                app_module._qlc_ws = ws
                readers.append(asyncio.create_task(app_module._qlc_reader(ws)))
                return ws
            try:
                return await body(connect)
            finally:
                for r in readers:
                    r.cancel()
                await asyncio.gather(*readers, return_exceptions=True)
        return asyncio.run(main())

    return app_module, run


def _ask(app_module, tag, timeout):
    return app_module._qlc_request_reply(f"QLC+API|getChannelsValues|1|1|{tag}",
                                         "getChannelsValues", timeout=timeout)


def test_a_late_reply_does_not_reach_the_next_caller(qlc):
    app_module, run = qlc

    async def body(connect):
        ws = connect()
        with pytest.raises(asyncio.TimeoutError):
            await _ask(app_module, "A", 0.05)              # QLC+ is slow: A gives up
        b = asyncio.create_task(_ask(app_module, "B", 1.0))
        await asyncio.sleep(0.01)
        ws.reply("QLC+API|getChannelsValues|late-for-A")
        ws.reply("QLC+API|getChannelsValues|for-B")
        return await b

    assert run(body) == "QLC+API|getChannelsValues|for-B"
    assert app_module._qlc_pending_responses == {}


def test_a_cancelled_caller_leaves_a_placeholder_too(qlc):
    app_module, run = qlc

    async def body(connect):
        ws = connect()
        a = asyncio.create_task(_ask(app_module, "A", 5.0))
        await asyncio.sleep(0.01)
        a.cancel()
        await asyncio.gather(a, return_exceptions=True)
        b = asyncio.create_task(_ask(app_module, "B", 1.0))
        await asyncio.sleep(0.01)
        ws.reply("QLC+API|getChannelsValues|late-for-A")
        ws.reply("QLC+API|getChannelsValues|for-B")
        return await b

    assert run(body).endswith("for-B")


def test_a_placeholder_lapses_if_its_reply_never_comes(qlc, monkeypatch):
    app_module, run = qlc
    monkeypatch.setattr(app_module, "QLC_LATE_REPLY_S", 0.05)

    async def body(connect):
        ws = connect()
        with pytest.raises(asyncio.TimeoutError):
            await _ask(app_module, "A", 0.02)              # its reply never comes
        await asyncio.sleep(0.1)
        b = asyncio.create_task(_ask(app_module, "B", 1.0))
        await asyncio.sleep(0.01)
        ws.reply("QLC+API|getChannelsValues|for-B")
        return await b

    assert run(body).endswith("for-B")


def test_requests_from_a_dropped_socket_are_forgotten(qlc):
    app_module, run = qlc

    async def body(connect):
        old = connect()
        with pytest.raises(asyncio.TimeoutError):
            await _ask(app_module, "A", 0.02)              # sent on the old socket
        old.reply(None)                                    # the old socket closes
        await asyncio.sleep(0.01)
        new = connect()
        b = asyncio.create_task(_ask(app_module, "B", 1.0))
        await asyncio.sleep(0.01)
        new.reply("QLC+API|getChannelsValues|for-B")
        return await b

    assert run(body).endswith("for-B")
    assert app_module._qlc_pending_responses == {}


def test_replies_still_go_in_order_to_waiting_callers(qlc):
    app_module, run = qlc

    async def body(connect):
        ws = connect()
        tasks = [asyncio.create_task(_ask(app_module, n, 1.0)) for n in "ABC"]
        await asyncio.sleep(0.01)
        for n in "ABC":
            ws.reply(f"QLC+API|getChannelsValues|for-{n}")
        return await asyncio.gather(*tasks)

    assert [r.rsplit("-", 1)[1] for r in run(body)] == ["A", "B", "C"]


def test_other_markers_are_not_affected(qlc):
    app_module, run = qlc

    async def body(connect):
        ws = connect()
        with pytest.raises(asyncio.TimeoutError):
            await _ask(app_module, "A", 0.02)
        b = asyncio.create_task(app_module._qlc_request_reply(
            "QLC+API|getFunctionStatus|7", "getFunctionStatus", timeout=1.0))
        await asyncio.sleep(0.01)
        ws.reply("QLC+API|getFunctionStatus|Running")
        return await b

    assert run(body).endswith("Running")


# ── the read-back waits for a cancelled run to finish ──

def test_next_readback_waits_for_the_cancelled_runs_restore(monkeypatch):
    """A run that timed out holds the slot until its task has really ended,
    so a second run can't write the test channel beside its restore."""
    import app as app_module
    monkeypatch.setattr(app_module, "_readback_current", [None])
    first_finished = threading.Event()
    calls = []

    def run_that_times_out(finished):
        calls.append("first")
        # The task carries on after _qlc_run gave up: its restore lands later.
        threading.Timer(0.3, lambda: (calls.append("first restored"), finished.set(),
                                      first_finished.set())).start()
        return {"status": "fail", "detail": "QLC+ didn't answer (TimeoutError).", "channel": 512}

    monkeypatch.setattr(app_module, "_dmx_readback_run", run_that_times_out)
    t0 = time.monotonic()
    app_module._dmx_readback()
    assert first_finished.is_set() and time.monotonic() - t0 >= 0.25
    assert app_module._readback_current == [None]

    def second(finished):
        calls.append("second")
        finished.set()
        return {"status": "ok", "channel": 512}

    monkeypatch.setattr(app_module, "_dmx_readback_run", second)
    app_module._dmx_readback()
    assert calls == ["first", "first restored", "second"]


def test_a_readback_that_never_finishes_frees_the_slot_in_time(monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, "_readback_current", [None])
    monkeypatch.setattr(app_module, "READBACK_FINISH_WAIT_S", 0.2)
    monkeypatch.setattr(app_module, "_dmx_readback_run",
                        lambda finished: {"status": "fail", "detail": "x", "channel": 512})
    t0 = time.monotonic()
    app_module._dmx_readback()
    assert 0.15 <= time.monotonic() - t0 < 1.5
    assert app_module._readback_current == [None]


def test_a_skipped_readback_does_not_wait(monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, "_readback_current", [None])
    monkeypatch.setattr(app_module, "_workspace_fixtures_readable", lambda: None)
    t0 = time.monotonic()
    assert app_module._dmx_readback()["status"] == "skip"
    assert time.monotonic() - t0 < 0.2


def test_markers_qlc_may_not_answer_get_no_placeholder(qlc):
    """A reply that may never come mustn't eat the next caller's (no chain
    of timeouts behind one unanswered request)."""
    app_module, run = qlc

    async def body(connect):
        ws = connect()
        with pytest.raises(asyncio.TimeoutError):
            await app_module._qlc_request_reply("QLC+API|isProjectLoaded", "isProjectLoaded", timeout=0.02)
        b = asyncio.create_task(app_module._qlc_request_reply(
            "QLC+API|isProjectLoaded", "isProjectLoaded", timeout=1.0))
        await asyncio.sleep(0.01)
        ws.reply("QLC+API|isProjectLoaded|false")
        return await b

    assert run(body).endswith("false")
    assert app_module._qlc_pending_responses == {}


def test_a_caller_cancelled_inside_send_leaves_a_placeholder(qlc):
    """websockets writes the frame, then waits on drain: a cancel there still
    gets a reply from QLC+."""
    app_module, run = qlc

    async def body(connect):
        ws = connect()
        stuck = asyncio.Event()

        async def send(cmd):
            ws.sent.append(cmd)
            if cmd.endswith("|A"):
                stuck.set()
                await asyncio.sleep(30)             # drain() on a full buffer

        ws.send = send
        a = asyncio.create_task(_ask(app_module, "A", 5.0))
        await stuck.wait()
        a.cancel()
        await asyncio.gather(a, return_exceptions=True)
        b = asyncio.create_task(_ask(app_module, "B", 1.0))
        await asyncio.sleep(0.01)
        ws.reply("QLC+API|getChannelsValues|late-for-A")
        ws.reply("QLC+API|getChannelsValues|for-B")
        return await b

    assert run(body).endswith("for-B")


def test_finished_is_set_only_after_the_cut_short_runs_restore(monkeypatch):
    """The real read-back, cancelled mid-test: its restore goes out first,
    then it says it has finished."""
    import app as app_module
    import mock_dmx
    mock_dmx.reset()
    monkeypatch.setattr(app_module, "MOCK_DMX", True)
    monkeypatch.setattr(app_module, "_mock_dmx", mock_dmx, raising=False)
    mock_dmx.apply_commands(["CH|512|7"])
    finished = threading.Event()
    order = []

    async def send(commands):
        if any(c.endswith(f"|{0xA5}") for c in commands):
            await asyncio.sleep(30)                  # QLC+ stops answering mid-test
        if commands == ["CH|512|7"]:
            order.append(("restore", finished.is_set()))
        mock_dmx.apply_commands(commands)

    monkeypatch.setattr(app_module, "_qlc_send_commands", send)

    async def main():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(app_module._dmx_readback_async(512, finished), 0.6)

    asyncio.run(main())
    assert order == [("restore", False)] and finished.is_set()
    assert mock_dmx.snapshot()["0/511"] == 7
    mock_dmx.reset()


def test_a_readback_whose_setup_raises_does_not_wait(monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, "_readback_current", [None])

    def boom():
        raise OSError("disk")

    monkeypatch.setattr(app_module, "_workspace_fixtures_readable", boom)
    t0 = time.monotonic()
    with pytest.raises(OSError):
        app_module._dmx_readback()
    assert time.monotonic() - t0 < 0.5 and app_module._readback_current == [None]
