"""Reads never ask QLC+ for a universe it doesn't have (#344).

QLC+ 4.14's getChannelsValues answers every channel asked for, across
universes, and SimpleDesk::getAbsoluteChannelValue returns without
releasing the universes lock for a universe it doesn't have: output and the
web server stop until QLC+ restarts. So the server works out how many
universes QLC+ has and never reads past them."""
import asyncio

import output_patch as op
import pytest

NS = "http://www.qlcplus.org/Workspace"
HEAD = '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE Workspace>\n'


def _ws(engine: str, doctype=True) -> bytes:
    return ((HEAD if doctype else '<?xml version="1.0"?>\n')
            + f'<Workspace xmlns="{NS}"><Engine>{engine}</Engine></Workspace>').encode()


def _fixture(universe: int) -> str:
    return f"<Fixture><ID>1</ID><Universe>{universe}</Universe><Address>0</Address><Channels>3</Channels></Fixture>"


# ── the pure rule ──

@pytest.mark.parametrize("data, count", [
    (None, 4),                                                                  # no file: QLC+'s default four
    (_ws('<InputOutputMap><Universe ID="0"/></InputOutputMap>', doctype=False), 4),  # not loaded (#434)
    (_ws('<InputOutputMap><Universe ID="0"/></InputOutputMap>' + _fixture(0)), 1),   # one-universe rig
    (_ws('<InputOutputMap><Universe ID="0"/><Universe ID="2"/></InputOutputMap>'), 3),  # gap filled
    (_ws('<InputOutputMap><Universe ID="0"/></InputOutputMap>' + _fixture(5)), 6),   # fixtures add theirs
    (_ws(_fixture(0)), 4),                                                     # no map: keeps the default four
    (_ws("<InputOutputMap/>"), 0),
    (b"not xml", 4),
])
def test_qlc_universe_count(data, count):
    assert op.qlc_universe_count(data) == count


# ── the server ──

@pytest.fixture
def app_module(monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, "_qlc_universe_limit", 1)
    return app_module


@pytest.mark.parametrize("live, file_count, last_live, limit", [
    (1, 4, None, 1),        # QLC+'s own answer wins over a file that says more
    (3, 1, 1, 3),
    (None, 4, 1, 1),        # can't ask: never more than QLC+ last said
    (None, 1, 4, 1),        # ...nor more than the file says
    (None, 4, None, 1),     # never asked: universe 1 only
    (0, 4, None, 0),
])
def test_choose_universe_limit(live, file_count, last_live, limit):
    assert op.choose_universe_limit(live, file_count, last_live) == limit


@pytest.fixture
def live_rig(app_module, tmp_path, monkeypatch):
    path = tmp_path / "default.qxw"
    path.write_bytes(_ws('<InputOutputMap><Universe ID="0"/><Universe ID="1"/></InputOutputMap>'))
    monkeypatch.setattr(app_module, "WORKSPACE_PATH", path)
    monkeypatch.setattr(app_module, "MOCK_DMX", False)
    monkeypatch.setattr(app_module, "_qlc_universe_live", None)
    monkeypatch.setattr(app_module, "_qlc_universe_stamp", None)

    class Host:
        opens_preview_copy = False

    monkeypatch.setattr(app_module, "HOST", Host())
    state = {"live": None, "stamp": "run-1", "asked": 0}

    def lines():
        state["asked"] += 1
        if state["live"] is None:
            raise RuntimeError("QLC+ didn't answer")
        return {"universes": [{}] * state["live"]}

    monkeypatch.setattr(app_module, "_qlc_output_lines", lines)
    monkeypatch.setattr(app_module, "_qlc_service_started_at", lambda: state["stamp"])
    return app_module, state


def test_qlc_itself_wins_over_the_file(live_rig):
    app_module, state = live_rig
    state["live"] = 1                 # the file lists 2, but QLC+ loaded 1
    assert app_module._refresh_qlc_universe_limit() == 1
    assert app_module.qlc_readable_channel(512) and not app_module.qlc_readable_channel(513)


def test_without_qlc_it_stays_on_universe_1_and_asks_again(live_rig):
    app_module, state = live_rig
    assert app_module._refresh_qlc_universe_limit() == 1      # QLC+ not up yet
    state["live"] = 2
    app_module._check_qlc_universes()                          # the probe loop
    assert app_module._qlc_universe_limit == 2
    asked = state["asked"]
    app_module._check_qlc_universes()                          # same QLC+ run: no need
    assert state["asked"] == asked
    state["stamp"], state["live"] = "run-2", 1                 # restarted behind our back
    app_module._check_qlc_universes()
    assert app_module._qlc_universe_limit == 1


def test_a_load_lowers_the_limit_first(live_rig, monkeypatch):
    app_module, state = live_rig
    monkeypatch.setattr(app_module, "_qlc_universe_limit", 4)
    app_module.WORKSPACE_PATH.write_bytes(_ws('<InputOutputMap><Universe ID="0"/></InputOutputMap>'))
    app_module._before_qlc_load()
    assert app_module._qlc_universe_limit == 1


def test_no_universes_no_probe(app_module, monkeypatch):
    monkeypatch.setattr(app_module, "_qlc_universe_limit", 0)
    monkeypatch.setattr(app_module, "MOCK_DMX", True)
    sent = []
    monkeypatch.setattr(app_module, "_qlc_run", lambda *a, **k: sent.append(a))
    assert app_module._qlc_probe_once() is None and sent == []


def test_a_read_never_asks_past_qlcs_universes(app_module, monkeypatch):
    asked = []

    async def reply(command, response_marker=None, timeout=2.0):
        asked.append(command)
        n = int(command.rsplit("|", 1)[1])
        return "QLC+API|getChannelsValues|" + "|".join(f"{i}|7|0|0" for i in range(1, n + 1))

    monkeypatch.setattr(app_module, "_qlc_request_reply", reply)
    monkeypatch.setattr(app_module, "_qlc_universe_live", 1)      # QLC+ has said it has one
    values = asyncio.run(app_module._fetch_channel_values(1030))
    assert asked == ["QLC+API|getChannelsValues|1|1|512"]
    assert max(values) == 512

    asked.clear()
    monkeypatch.setattr(app_module, "_qlc_universe_limit", 3)
    asyncio.run(app_module._fetch_channel_values(1030))
    assert asked == ["QLC+API|getChannelsValues|1|1|1030"]

    asked.clear()
    monkeypatch.setattr(app_module, "_qlc_universe_limit", 0)
    assert asyncio.run(app_module._fetch_channel_values(10)) == {} and asked == []


def test_channel_test_on_a_universe_qlc_lacks_says_why(app_module, monkeypatch):
    monkeypatch.setattr(app_module, "get_workspace_fixtures", lambda: [
        {"id": 7, "name": "Far", "universe": 2, "address": 0, "channels": 3}])
    touched = []
    monkeypatch.setattr(app_module, "_channel_test_level", lambda ch: touched.append(ch) or 0)
    client = app_module.app.test_client()
    monkeypatch.setattr(app_module, "_qlc_universe_live", 1)     # QLC+ said: one universe
    resp = client.post("/api/fixture_test", json={"fixture_id": 7, "channel": 0, "value": 200})
    assert resp.status_code == 409
    assert "no universe 3" in resp.get_json()["error"]
    monkeypatch.setattr(app_module, "_qlc_universe_live", None)  # not asked yet
    resp = client.post("/api/fixture_test", json={"fixture_id": 7, "channel": 0, "value": 200})
    assert resp.status_code == 409 and "hasn't said yet" in resp.get_json()["error"]
    assert touched == []


def test_channel_test_reads_a_fixture_in_a_later_universe(app_module, monkeypatch):
    monkeypatch.setattr(app_module, "_qlc_universe_limit", 3)
    monkeypatch.setattr(app_module, "get_workspace_fixtures", lambda: [
        {"id": 7, "name": "Far", "universe": 2, "address": 4, "channels": 3}])
    read, sent = [], []
    monkeypatch.setattr(app_module, "_channel_test_level", lambda ch: read.append(ch) or 30)
    monkeypatch.setattr(app_module, "_channel_test_send", lambda ch, v: sent.append((ch, v)) or True)
    monkeypatch.setattr(app_module, "_channel_test_arm", lambda hold: None)
    monkeypatch.setattr(app_module, "_channel_test", None)
    client = app_module.app.test_client()
    resp = client.post("/api/fixture_test", json={"fixture_id": 7, "channel": 1, "value": 200})
    assert resp.status_code == 200, resp.get_json()
    assert read == [2 * 512 + 4 + 1 + 1] and sent == [(1030, 200)]
    monkeypatch.setattr(app_module, "_channel_test", None)


def test_a_reconnect_reads_universe_1_until_qlc_is_asked_again(live_rig):
    """A new connection may be to a QLC+ restarted, or given another project,
    behind the server's back: the old count could be too big."""
    app_module, state = live_rig
    state["live"] = 2
    assert app_module._refresh_qlc_universe_limit() == 2
    app_module._qlc_universe_after_reconnect()       # what the loop thread does
    assert app_module._qlc_universe_limit == 1 and not app_module.qlc_readable_channel(513)
    state["live"] = 1
    app_module._check_qlc_universes()
    assert app_module._qlc_universe_limit == 1 and app_module._qlc_universe_live == 1


def test_until_qlc_answers_no_systemctl_call(live_rig, monkeypatch):
    app_module, state = live_rig
    calls = []
    monkeypatch.setattr(app_module, "_qlc_service_started_at", lambda: calls.append(1) or "run-1")
    app_module._check_qlc_universes()                # QLC+ not answering
    assert calls == [] and app_module._qlc_universe_limit == 1


def test_a_read_past_universe_one_waits_for_qlcs_count_after_a_reconnect(app_module, monkeypatch):
    """Cut to universe 1, a save would record universes 2+ as 0."""
    asked = []

    async def reply(command, response_marker=None, timeout=2.0):
        asked.append(command)
        n = int(command.rsplit("|", 1)[1])
        return "QLC+API|getChannelsValues|" + "|".join(f"{i}|7|0|0" for i in range(1, n + 1))

    monkeypatch.setattr(app_module, "_qlc_request_reply", reply)
    monkeypatch.setattr(app_module, "MOCK_DMX", False)
    monkeypatch.setattr(app_module, "_qlc_universe_live", None)
    monkeypatch.setattr(app_module, "_qlc_universe_limit", 1)
    monkeypatch.setattr(app_module, "UNIVERSE_COUNT_WAIT_S", 0.3)

    # QLC+ hasn't said: a read past universe 1 fails rather than return a cut one
    assert asyncio.run(app_module._fetch_channel_values(1030)) == {} and asked == []
    # A read inside universe 1 needs no count
    assert len(asyncio.run(app_module._fetch_channel_values(20))) == 20

    # QLC+ answers while the read waits
    async def answered_during_wait():
        async def answer():
            await asyncio.sleep(0.1)
            monkeypatch.setattr(app_module, "_qlc_universe_live", 3)
            monkeypatch.setattr(app_module, "_qlc_universe_limit", 3)
        task = asyncio.ensure_future(answer())
        values = await app_module._fetch_channel_values(1030)
        await task
        return values

    asked.clear()
    assert len(asyncio.run(answered_during_wait())) == 1030


def test_a_refused_read_says_why(app_module, monkeypatch):
    monkeypatch.setattr(app_module, "MOCK_DMX", False)
    monkeypatch.setattr(app_module, "_qlc_universe_live", None)
    monkeypatch.setattr(app_module, "_qlc_universe_limit", 1)
    monkeypatch.setattr(app_module, "UNIVERSE_COUNT_WAIT_S", 0.0)
    monkeypatch.setattr(app_module, "_qlc_universe_refused_at", None)
    assert app_module._universe_notice() is None
    assert asyncio.run(app_module._fetch_channel_values(1030)) == {}
    assert "how many universes" in app_module._universe_notice()
