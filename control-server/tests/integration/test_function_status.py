"""Starting and stopping QLC+ functions over the WebSocket, against a fake
QLC+ that answers the way 4.14.4 does (#424).

- QLC+ sends nothing back for setFunctionStatus.
- getFunctionStatus answers Running, Stopped, or Undefined for an id it
  doesn't have.
- A start or stop takes effect on the next master-timer tick, and a stop is
  ignored while the function isn't running yet.

The real reader (_qlc_reader) hands replies to waiters, so this goes through
the same dispatch as the Pi."""
import asyncio
import time

import pytest


class FakeQLC:
    def __init__(self, functions, tick_s=0.02, ignore_stops=0):
        self.status = dict(functions)        # id -> "Running" | "Stopped"
        self.tick_s = tick_s
        self.ignore_stops = ignore_stops     # drop this many stops (not yet ticked)
        self.sent = []
        self.inbox = asyncio.Queue()

    async def send(self, cmd):
        self.sent.append(cmd)
        parts = cmd.split("|")
        if parts[:2] == ["QLC+API", "setFunctionStatus"]:
            fid, on = int(parts[2]), parts[3] == "1"
            if fid not in self.status:
                return
            if not on and self.ignore_stops:
                self.ignore_stops -= 1
                return
            new = "Running" if on else "Stopped"
            asyncio.get_running_loop().call_later(self.tick_s, self.status.__setitem__, fid, new)
        elif parts[:2] == ["QLC+API", "getFunctionStatus"]:
            status = self.status.get(int(parts[2]), "Undefined")
            self.inbox.put_nowait(f"QLC+API|getFunctionStatus|{status}")

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.inbox.get()

    async def close(self):
        pass

    def sets(self):
        return [c for c in self.sent if "setFunctionStatus" in c]


@pytest.fixture
def qlc(monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, "MOCK_DMX", False)
    monkeypatch.setattr(app_module, "_qlc_pending_responses", {})
    holder = {}

    async def ensure():
        return holder["ws"]

    monkeypatch.setattr(app_module, "_ensure_qlc_ws", ensure)

    def run(fake, coro_fn):
        async def main():
            holder["ws"] = fake
            fake.inbox = asyncio.Queue()        # one per event loop
            app_module._qlc_ws_lock = asyncio.Lock()
            reader = asyncio.create_task(app_module._qlc_reader(fake))
            try:
                return await coro_fn()
            finally:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
        return asyncio.run(main())

    monkeypatch.setattr(app_module, "_qlc_ws_lock", None)
    return app_module, run


def test_start_reads_running_back_without_waiting_for_a_reply(qlc):
    app_module, run = qlc
    fake = FakeQLC({7: "Stopped"})
    t0 = time.monotonic()
    settled, reply = run(fake, lambda: app_module._set_function_status_async(7, True))
    assert settled and reply == "QLC+API|getFunctionStatus|Running"
    assert time.monotonic() - t0 < 0.4       # the old code waited out 2 s every time
    assert fake.sets() == ["QLC+API|setFunctionStatus|7|1"]


def test_stop_reads_stopped_back(qlc):
    app_module, run = qlc
    fake = FakeQLC({7: "Running"})
    settled, reply = run(fake, lambda: app_module._set_function_status_async(7, False))
    assert settled and reply.endswith("|Stopped")


def test_a_stop_qlc_ignored_is_sent_again(qlc):
    app_module, run = qlc
    fake = FakeQLC({7: "Running"}, ignore_stops=1)
    settled, _ = run(fake, lambda: app_module._set_function_status_async(7, False))
    assert settled
    assert fake.sets().count("QLC+API|setFunctionStatus|7|0") >= 2


def test_starting_a_function_qlc_does_not_have_raises(qlc):
    app_module, run = qlc
    fake = FakeQLC({})
    with pytest.raises(LookupError, match="doesn't have function 9"):
        run(fake, lambda: app_module._set_function_status_async(9, True))


def test_stopping_a_function_qlc_does_not_have_counts_as_stopped(qlc):
    app_module, run = qlc
    fake = FakeQLC({})
    settled, reply = run(fake, lambda: app_module._set_function_status_async(9, False))
    assert settled and reply.endswith("|Undefined")


def test_a_stop_that_never_lands_is_not_settled(qlc, monkeypatch):
    app_module, run = qlc
    monkeypatch.setattr(app_module, "FUNCTION_STATUS_SETTLE_S", 0.15)
    fake = FakeQLC({7: "Running"}, ignore_stops=1000)
    settled, reply = run(fake, lambda: app_module._set_function_status_async(7, False))
    assert not settled and reply.endswith("|Running")


class Silent(FakeQLC):
    async def send(self, cmd):
        self.sent.append(cmd)


def test_no_status_reply_is_not_settled(qlc):
    app_module, run = qlc
    fake = Silent({7: "Stopped"})
    settled, reply = run(fake, lambda: app_module._set_function_status_async(7, True))
    assert not settled and "didn't confirm" in reply
    assert fake.sent[0] == "QLC+API|setFunctionStatus|7|1"


# ── _send_function_status: what the chase routes and blackout see ──

@pytest.fixture
def send(qlc, monkeypatch):
    app_module, run = qlc
    current = {}

    def fake_qlc_run(coro, timeout=10):
        return run(current["fake"], lambda: coro)

    monkeypatch.setattr(app_module, "_qlc_run", fake_qlc_run)

    def call(fake, fid, running):
        current["fake"] = fake
        return app_module._send_function_status(fid, running)
    return app_module, call


def test_send_start_ok(send):
    app_module, call = send
    ok, raw = call(FakeQLC({7: "Stopped"}), 7, True)
    assert ok and raw.endswith("|Running")


def test_send_start_of_a_function_qlc_lacks_fails_with_a_reason(send):
    app_module, call = send
    ok, raw = call(FakeQLC({}), 7, True)
    assert not ok and "doesn't have function 7 loaded" in raw


def test_send_stop_that_stays_running_fails(send, monkeypatch):
    app_module, call = send
    monkeypatch.setattr(app_module, "FUNCTION_STATUS_SETTLE_S", 0.1)
    ok, raw = call(FakeQLC({7: "Running"}, ignore_stops=1000), 7, False)
    assert not ok and "still reports function 7 running" in raw


def test_a_started_chase_is_tracked_and_blackout_stops_it(send, monkeypatch):
    app_module, call = send
    monkeypatch.setattr(app_module, "_qlc_started_chases", set())
    monkeypatch.setattr(app_module, "_find_function_element",
                        lambda fid, function_type=None: {"Name": "Chase"})
    monkeypatch.setattr(app_module, "_emit", lambda *a: None)
    fake = FakeQLC({7: "Stopped"})
    call(fake, 7, True)                         # point the fake _qlc_run at it
    ok, _ = app_module.set_function_status(7, True)
    assert ok and app_module._qlc_started_chases == {7}
    assert app_module._stop_qlc_chases() == []
    assert app_module._qlc_started_chases == set()
    assert fake.status[7] == "Stopped"


def test_a_chase_qlc_lacks_is_not_tracked(send, monkeypatch):
    app_module, call = send
    monkeypatch.setattr(app_module, "_qlc_started_chases", set())
    call(FakeQLC({}), 7, True)
    ok, raw = app_module.set_function_status(7, True)
    assert not ok and app_module._qlc_started_chases == set()


def test_a_start_qlc_did_not_confirm_is_still_tracked(send, monkeypatch):
    """The start went out, so QLC+ runs it: a blackout must still stop it."""
    app_module, call = send
    monkeypatch.setattr(app_module, "_qlc_started_chases", set())
    call(Silent({7: "Stopped"}), 7, True)
    ok, raw = app_module.set_function_status(7, True)
    assert ok and app_module._qlc_started_chases == {7}


def test_a_stop_qlc_did_not_confirm_stays_listed(send, monkeypatch):
    app_module, call = send
    monkeypatch.setattr(app_module, "_qlc_started_chases", {7})
    call(Silent({7: "Running"}), 7, False)
    ok, raw = app_module.set_function_status(7, False)
    assert not ok and app_module._qlc_started_chases == {7}


def test_a_blackout_sends_every_stop_before_reading_any_back(send, monkeypatch):
    """Confirming each stop before sending the next put the last chase's
    stop seconds late when QLC+ was slow to answer reads."""
    app_module, call = send
    monkeypatch.setattr(app_module, "_qlc_started_chases", {3, 5, 7})
    monkeypatch.setattr(app_module, "_find_function_element",
                        lambda fid, function_type=None: {"Name": f"Chase {fid}"})
    stopped = []
    monkeypatch.setattr(app_module, "_emit", lambda event, data: stopped.append(data["chase_id"]))
    fake = FakeQLC({3: "Running", 5: "Running", 7: "Running"})
    call(fake, 3, False)                        # point the fake _qlc_run at it
    fake.sent.clear()
    monkeypatch.setattr(app_module, "_qlc_started_chases", {3, 5, 7})
    assert app_module._stop_qlc_chases() == []
    first_read = next(i for i, c in enumerate(fake.sent) if "getFunctionStatus" in c)
    assert [c for c in fake.sent[:first_read]] == [
        "QLC+API|setFunctionStatus|3|0", "QLC+API|setFunctionStatus|5|0", "QLC+API|setFunctionStatus|7|0"]
    assert sorted(stopped) == [3, 5, 7] and app_module._qlc_started_chases == set()


def test_a_blackout_keeps_listed_the_chases_qlc_did_not_confirm(send, monkeypatch):
    app_module, call = send
    monkeypatch.setattr(app_module, "FUNCTION_STATUS_SETTLE_S", 0.1)
    monkeypatch.setattr(app_module, "_find_function_element",
                        lambda fid, function_type=None: {"Name": "Chase"})
    monkeypatch.setattr(app_module, "_emit", lambda *a: None)

    class StuckOn7(FakeQLC):
        async def send(self, cmd):
            if cmd == "QLC+API|setFunctionStatus|7|0":
                self.sent.append(cmd)
                return
            await super().send(cmd)

    fake = StuckOn7({3: "Running", 7: "Running"})
    call(fake, 3, False)
    monkeypatch.setattr(app_module, "_qlc_started_chases", {3, 7})
    assert app_module._stop_qlc_chases() == [7]
    assert app_module._qlc_started_chases == {7}
