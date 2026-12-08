"""The server around a desktop host: restarts, the look afterwards, the QLC+
login, and what /api/status says."""
import asyncio
import types

import pytest
from host import basic_auth_headers


class FakeDesktop:
    """DesktopHost's answers, without a process behind them."""

    def __init__(self, tmp_path, reload=True):
        from desktop_host import DesktopHost

        self.host = DesktopHost(workspace=tmp_path / "w.qxw", run_dir=tmp_path / "qlc",
                                env={"QLC_BIN": "/nowhere/qlcplus"}, platform="linux")
        self.calls = []
        self.host.restart_qlc = lambda: self._done("restart", {"reloaded": True} if reload else {})
        self.host.recover_qlc = lambda: self._done("recover", {})

    def _done(self, call, extra):
        self.calls.append(call)
        return {"success": True, "output": "", "error": "", **extra}


@pytest.fixture
def desktop(flask_client, monkeypatch, tmp_path):
    """(client, app module, fake desktop, commands sent to QLC+)."""
    import app as app_module

    fake = FakeDesktop(tmp_path)
    monkeypatch.setattr(app_module, "HOST", fake.host)
    monkeypatch.setattr(app_module, "_ensure_even_master", lambda: 0)
    client, sent = flask_client
    return client, app_module, fake, sent


# ── Restarting ──

def test_a_reload_puts_the_grand_master_back(desktop, monkeypatch):
    _, app_module, fake, sent = desktop
    monkeypatch.setattr(app_module, "_grand_master_level", 128)

    def reload():
        app_module._grand_master_level = 255      # QLC+ reports its reset
        return {"success": True, "reloaded": True}

    monkeypatch.setattr(fake.host, "restart_qlc", reload)
    assert app_module._restart_qlc()["success"] is True
    assert app_module.grand_master.command(128) in sent
    assert app_module._grand_master_level == 128


def test_a_reload_at_full_sends_nothing(desktop, monkeypatch):
    _, app_module, _, sent = desktop
    monkeypatch.setattr(app_module, "_grand_master_level", app_module.grand_master.FULL)
    app_module._restart_qlc()
    assert sent == []


def test_the_watchdog_restarts_the_process_not_just_the_project(desktop, monkeypatch):
    _, app_module, fake, _ = desktop
    monkeypatch.setattr(app_module, "_qlc_watch", app_module.qlc_watchdog.new_state())
    monkeypatch.setattr(app_module, "QLC_AUTO_RESTART", True)
    monkeypatch.setattr(app_module, "_qlc_link_ok", lambda: False)
    for second in range(0, 600, 30):
        if app_module._qlc_watchdog_tick(second, probe=lambda: False, service_active=True) == "restart":
            break
    assert fake.calls == ["recover"]


# ── The look comes back ──

class _Stop(Exception):
    pass


def _saver_run(app_module, monkeypatch, between_rounds):
    """Run the last-look saver for two rounds; returns how often it restored."""
    restores, rounds = [], []

    def sleep(_seconds):
        if len(rounds) == 2:
            raise _Stop
        rounds.append(1)
        between_rounds()

    monkeypatch.setattr(app_module, "time", types.SimpleNamespace(sleep=sleep, strftime=lambda *a: ""))
    monkeypatch.setattr(app_module, "_restore_after_qlc_restart", lambda: restores.append(1))
    monkeypatch.setattr(app_module, "get_current_channel_values", dict)
    with pytest.raises(_Stop):
        app_module._last_look_saver_loop()
    return len(restores)


@pytest.mark.parametrize("what", ["starts", "reloads"])
def test_the_look_is_restored_after_qlc_starts_or_reloads(desktop, monkeypatch, what):
    _, app_module, fake, _ = desktop
    fake.host.supervisor.starts = 1
    done = []

    def change():
        if not done:
            target = fake.host.supervisor if what == "starts" else fake.host
            setattr(target, what, getattr(target, what) + 1)
            done.append(1)

    assert _saver_run(app_module, monkeypatch, change) == 1


def test_the_look_is_restored_when_the_server_starts(desktop, monkeypatch):
    """QLC+ starts dark with the server, however long the computer has been up."""
    _, app_module, _, _ = desktop
    applied = []
    monkeypatch.setattr(app_module, "_load_last_look", lambda: {"1": 200})
    monkeypatch.setattr(app_module, "_show_blacked_out", lambda boot=False: False)
    monkeypatch.setattr(app_module, "get_current_channel_values", lambda: {"1": 0})
    monkeypatch.setattr(app_module, "set_channel_values", lambda pairs: applied.append(dict(pairs)) or True)
    app_module._boot_restore_last_look()
    assert applied == [{"1": 200}]


# ── What the API says ──

def test_status_reports_the_process(desktop):
    client, _, _, _ = desktop
    body = client.get("/api/status").get_json()
    assert body["host"] == "desktop"
    assert body["qlc_process"] == {"state": "stopped", "error": None, "restarts": 0}
    assert body["log_sources"] == ["qlcplus-web"]
    assert body["capabilities"]["logs"] is True and body["capabilities"]["pi_health"] is False


def test_status_elsewhere_has_no_process_field(flask_client):
    client, _ = flask_client
    assert "qlc_process" not in client.get("/api/status").get_json()


def test_the_log_route_reads_the_file(desktop):
    client, _, fake, _ = desktop
    fake.host.qlc_log.parent.mkdir(parents=True)
    fake.host.qlc_log.write_text("started\nready\n")
    body = client.get("/api/diagnostics/logs/qlcplus-web?n=1").get_json()
    assert body["success"] is True and body["lines"] == ["ready"]


# ── The QLC+ login ──

def test_basic_auth_headers():
    assert basic_auth_headers("lights", "se:cret") == {"Authorization": "Basic bGlnaHRzOnNlOmNyZXQ="}


@pytest.mark.parametrize("login,expected", [
    (("lights", "secret"), basic_auth_headers("lights", "secret")["Authorization"]),
    (None, None),
])
def test_the_websocket_carries_the_login(monkeypatch, login, expected):
    import app as app_module
    import websockets

    seen = []

    async def connect_once():
        async def handler(ws):
            seen.append(ws.request.headers.get("Authorization"))
            await ws.wait_closed()

        async with websockets.serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            monkeypatch.setattr(app_module, "QLC_WS_URL", f"ws://127.0.0.1:{port}/qlcplusWS")
            monkeypatch.setattr(app_module, "_qlc_ws_lock", asyncio.Lock())
            ws = await app_module._ensure_qlc_ws()
            for _ in range(100):
                if seen:
                    break
                await asyncio.sleep(0.01)
            await ws.close()

    monkeypatch.setattr(app_module, "MOCK_DMX", False)
    monkeypatch.setattr(app_module, "QLC_AUTH", login)
    monkeypatch.setattr(app_module, "_qlc_ws", None)
    monkeypatch.setattr(app_module, "_emit", lambda *a: None)
    asyncio.run(connect_once())
    assert seen == [expected]
