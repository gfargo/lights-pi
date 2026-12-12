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
    (_ws('<InputOutputMap><Universe ID="0"/></InputOutputMap>' + _fixture(0)), 1),   # the studio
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


def test_refresh_reads_the_workspace(app_module, tmp_path, monkeypatch):
    path = tmp_path / "default.qxw"
    path.write_bytes(_ws('<InputOutputMap><Universe ID="0"/><Universe ID="1"/></InputOutputMap>'))
    monkeypatch.setattr(app_module, "WORKSPACE_PATH", path)

    class Host:
        opens_preview_copy = False

    monkeypatch.setattr(app_module, "HOST", Host())
    assert app_module._refresh_qlc_universe_limit() == 2
    assert app_module.qlc_readable_channel(1024) and not app_module.qlc_readable_channel(1025)


def test_a_read_never_asks_past_qlcs_universes(app_module, monkeypatch):
    asked = []

    async def reply(command, response_marker=None, timeout=2.0):
        asked.append(command)
        n = int(command.rsplit("|", 1)[1])
        return "QLC+API|getChannelsValues|" + "|".join(f"{i}|7|0|0" for i in range(1, n + 1))

    monkeypatch.setattr(app_module, "_qlc_request_reply", reply)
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
    resp = client.post("/api/fixture_test", json={"fixture_id": 7, "channel": 0, "value": 200})
    assert resp.status_code == 409
    assert "no universe 3" in resp.get_json()["error"]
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
